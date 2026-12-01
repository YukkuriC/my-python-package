#!/usr/bin/env python3
# region 文档说明
"""
Minecraft NeoForge Mods 依赖树解析器

解析 mods 目录下的所有 jar 文件，提取：
1. META-INF/neoforge.mods.toml 中的 mod 信息与依赖
   - 指向 neoforge / minecraft 的依赖视为游戏基础内容，直接丢弃
   - 未声明 type 的依赖归一化为 required
2. META-INF/jarjar/metadata.json 中嵌套 jar（递归）

构建依赖图，为后续操作提供数据结构基础。

功能：
- 默认：打印依赖摘要，可选 --json 导出
- --dedupe：顶层 jar 按 modId 去重，保留版本号最大者
- --prune <modId或文件名>：删除指定 jar 及其上下 required 依赖链路
- 以上破坏性操作默认只列出，加 --apply 才执行

jarjar 聚类规则（有向）：
- 一个顶层 jar 及其内部所有嵌套 jar 视为同一「文件聚类」
- metadata.json 中的每条 jarjar 条目：父 jar（含该条目）的顶层文件
  指向「被引用嵌套 jar 所在顶层文件」，形成有向边 src_root -> tgt_root
- 同聚类内部引用（src_root == tgt_root）忽略
- 不使用 group:artifact 全局反查，避免产生反向/自环/跨聚类误连

无 toml 的 jar：
- 顶层或嵌套 jar 若无 neoforge.mods.toml，使用占位 modId：
  顶层：@file:<文件名去 .jar>
  嵌套：@file:<父文件名!内部路径去 .jar>
- 占位节点 is_placeholder=True，不参与同 modId 去重与承接方竞争，
  但仍完整参与 jarjar 建边与 prune 的文件级传播
"""
# endregion

# region 导入
from __future__ import annotations

import json
import re
import sys
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

try:
    import tomllib
except ImportError:  # pragma: no cover
    import tomli as tomllib
# endregion

# region 常量
_MODS_TOML = 'META-INF/neoforge.mods.toml'
_JARJAR_JSON = 'META-INF/jarjar/metadata.json'

_IGNORED_DEP_TARGETS = {'neoforge', 'minecraft'}

# 占位 modId 前缀：用于「仅有 jarjar 无 toml」的 jar
_PLACEHOLDER_MODID_PREFIX = '@file:'
# endregion


# region 数据结构
@dataclass
class Dependency:
    mod_id: str
    type: str
    version_range: str = '*'
    ordering: str = 'NONE'
    side: str = 'BOTH'
    owner_mod_id: str = ''

    def __repr__(self) -> str:
        return (
            f'Dep({self.owner_mod_id} -> {self.mod_id} '
            f'[{self.type}] {self.version_range})'
        )


@dataclass
class JarjarRef:
    """一条 jarjar 声明：来源节点 -> 目标坐标"""

    src_nid: str
    group: str
    artifact: str
    version: str
    path: str


@dataclass
class ModNode:
    node_id: str
    jar_path: Path
    inner_path: str | None

    mod_id: str = ''
    version: str = ''
    name: str = ''
    mod_metas: list[dict] = field(default_factory=list)

    dependencies: list[Dependency] = field(default_factory=list)

    children: list[str] = field(default_factory=list)
    parent: str | None = None

    jarjar_group: str = ''
    jarjar_artifact: str = ''
    jarjar_version: str = ''

    # 是否为「无 toml，使用文件名占位 modId」的节点
    is_placeholder: bool = False

    def is_nested(self) -> bool:
        return self.parent is not None or self.inner_path is not None

    def root_jar_name(self) -> str:
        return self.jar_path.name

    def __repr__(self) -> str:
        v = f'@{self.version}' if self.version else ''
        return f'ModNode({self.mod_id}{v}, id={self.node_id})'


# endregion


# region 版本号比较
def _parse_version(ver: str) -> tuple:
    if not ver:
        return ()
    parts = re.findall(r'\d+|[A-Za-z]+', ver)
    tokens: list[tuple[int, object]] = []
    for p in parts:
        if p.isdigit():
            tokens.append((0, int(p)))
        else:
            low = p.lower()
            rank = {
                'snapshot': -4,
                'alpha': -3,
                'beta': -2,
                'pre': -1,
                'rc': -1,
            }.get(low, 0)
            tokens.append((rank if rank else 1, low))
    return tuple(tokens)


def compare_versions(a: str, b: str) -> int:
    ta, tb = _parse_version(a), _parse_version(b)
    n = max(len(ta), len(tb))
    pad_num = (0, 0)
    ta_p = ta + (pad_num,) * (n - len(ta))
    tb_p = tb + (pad_num,) * (n - len(tb))
    if ta_p < tb_p:
        return -1
    if ta_p > tb_p:
        return 1
    return 0


# endregion


# region TOML / metadata 解析
def _read_zip_entry(zf: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        return zf.read(name)
    except KeyError:
        return None


def _parse_neoforge_toml(raw: bytes) -> tuple[list[dict], list[Dependency]]:
    data = tomllib.loads(raw.decode('utf-8', errors='replace'))
    mods = data.get('mods', []) or []

    deps: list[Dependency] = []
    deps_section = data.get('dependencies', {}) or {}
    for owner_id, dep_list in deps_section.items():
        if isinstance(dep_list, dict):
            dep_list = [dep_list]
        for d in dep_list or []:
            target_id = str(d.get('modId', ''))
            if target_id in _IGNORED_DEP_TARGETS:
                continue
            dep_type = str(d.get('type', '') or '').strip().lower()
            if not dep_type:
                dep_type = 'required'
            deps.append(
                Dependency(
                    mod_id=target_id,
                    type=dep_type,
                    version_range=str(d.get('versionRange', '*')),
                    ordering=str(d.get('ordering', 'NONE')),
                    side=str(d.get('side', 'BOTH')),
                    owner_mod_id=owner_id,
                )
            )
    return mods, deps


def _parse_jarjar_metadata(raw: bytes) -> list[dict]:
    try:
        data = json.loads(raw.decode('utf-8', errors='replace'))
    except json.JSONDecodeError:
        return []
    return data.get('jars', []) or []


# endregion


# region 占位 modId 工具
def _placeholder_mod_id_for_top(jar_name: str) -> str:
    stem = jar_name
    if stem.lower().endswith('.jar'):
        stem = stem[:-4]
    return f'{_PLACEHOLDER_MODID_PREFIX}{stem}'


def _placeholder_mod_id_for_nested(outer_name: str, inner_path: str) -> str:
    stem = inner_path
    if stem.lower().endswith('.jar'):
        stem = stem[:-4]
    return f'{_PLACEHOLDER_MODID_PREFIX}{outer_name}!/{stem}'


# endregion


# region 图构建
class ModDependencyGraph:
    """mod 依赖图

    jarjar 有向文件级依赖：
    - 记录每条 jarjar 声明 (src_nid, group, artifact, version)
    - 建边时：src_root = 声明所在节点的顶层名；
              tgt 节点 = 按 (group, artifact) 且版本最接近的唯一嵌套节点；
              tgt_root = tgt 节点的顶层名；
              若 src_root != tgt_root，则添加有向边 src_root -> tgt_root
    """

    def __init__(self, mods_dir: Path):
        self.mods_dir = Path(mods_dir)
        self.nodes: dict[str, ModNode] = {}
        self.mod_id_index: dict[str, list[str]] = {}
        self.jarjar_index: dict[str, list[str]] = {}

        self.jarjar_refs: list[JarjarRef] = []

        self.cluster_members: dict[str, list[str]] = {}
        self.cluster_mod_ids: dict[str, set[str]] = {}

        self.jarjar_file_edges: dict[str, set[str]] = {}
        self.jarjar_file_reverse: dict[str, set[str]] = {}

        self.canonical_by_mod_id: dict[str, str] = {}

    # region 构建
    def build(self) -> None:
        if not self.mods_dir.is_dir():
            raise NotADirectoryError(f'mods 目录不存在: {self.mods_dir}')

        for jar in sorted(self.mods_dir.glob('*.jar')):
            self._process_jar_file(jar)

        self._rebuild_indexes()
        self._rebuild_clusters()
        self._rebuild_canonical()

    def _process_jar_file(self, jar: Path) -> None:
        node_id = jar.name
        try:
            zf = zipfile.ZipFile(jar)
        except zipfile.BadZipFile:
            print(f'[WARN] 不是有效的 zip/jar: {jar}', file=sys.stderr)
            return
        with zf:
            meta_raw = _read_zip_entry(zf, _MODS_TOML)
            if meta_raw:
                self._load_mod_node(node_id, jar, None, meta_raw)
            else:
                node = self.nodes.get(node_id)
                if node is None:
                    node = ModNode(node_id=node_id, jar_path=jar, inner_path=None)
                    self.nodes[node_id] = node
                if not node.mod_id:
                    node.mod_id = _placeholder_mod_id_for_top(jar.name)
                    node.name = jar.name
                    node.is_placeholder = True
            self._process_jarjar(node_id, jar, None, zf)

    def _process_jarjar(
        self,
        parent_id: str,
        outer_jar: Path,
        inner_path_prefix: str | None,
        zf: zipfile.ZipFile,
    ) -> None:
        raw = _read_zip_entry(zf, _JARJAR_JSON)
        if raw is None:
            return

        entries = _parse_jarjar_metadata(raw)
        for entry in entries:
            path = entry.get('path', '')
            if not path:
                continue
            ident = entry.get('identifier', {}) or {}
            ver = entry.get('version', {}) or {}
            group = ident.get('group', '')
            artifact = ident.get('artifact', '')
            artifact_version = ver.get('artifactVersion', '') or ver.get('range', '')

            self.jarjar_refs.append(
                JarjarRef(
                    src_nid=parent_id,
                    group=group,
                    artifact=artifact,
                    version=artifact_version,
                    path=path,
                )
            )

            full_inner = f'{inner_path_prefix}/{path}' if inner_path_prefix else path
            child_id = f'{outer_jar.name}!/{full_inner}'

            try:
                child_bytes = zf.read(path)
            except KeyError:
                print(f'[WARN] jarjar 路径不存在 {child_id}', file=sys.stderr)
                continue

            child = ModNode(
                node_id=child_id,
                jar_path=outer_jar,
                inner_path=full_inner,
                parent=parent_id,
                jarjar_group=group,
                jarjar_artifact=artifact,
                jarjar_version=artifact_version,
            )
            self.nodes[child_id] = child
            if parent_id in self.nodes:
                self.nodes[parent_id].children.append(child_id)

            try:
                child_zf = zipfile.ZipFile(BytesIO(child_bytes))
            except zipfile.BadZipFile:
                print(f'[WARN] 嵌套 jar 不是有效 zip: {child_id}', file=sys.stderr)
                continue
            with child_zf:
                sub_meta = _read_zip_entry(child_zf, _MODS_TOML)
                if sub_meta:
                    self._load_mod_node(child_id, outer_jar, full_inner, sub_meta)
                else:
                    if not child.mod_id:
                        child.mod_id = _placeholder_mod_id_for_nested(
                            outer_jar.name, full_inner
                        )
                        child.name = child.mod_id
                        child.is_placeholder = True
                self._process_jarjar(child_id, outer_jar, full_inner, child_zf)

    def _load_mod_node(
        self,
        node_id: str,
        jar: Path,
        inner_path: str | None,
        meta_raw: bytes,
    ) -> None:
        mods, deps = _parse_neoforge_toml(meta_raw)
        node = self.nodes.get(node_id)
        if node is None:
            node = ModNode(node_id=node_id, jar_path=jar, inner_path=inner_path)
            self.nodes[node_id] = node
        node.mod_metas = mods
        node.dependencies = deps
        if mods:
            first = mods[0]
            node.mod_id = str(first.get('modId', ''))
            node.version = str(first.get('version', ''))
            node.name = str(first.get('displayName', '') or node.mod_id)
            node.is_placeholder = False

    # endregion

    # region 索引
    def _rebuild_indexes(self) -> None:
        self.mod_id_index.clear()
        self.jarjar_index.clear()
        for nid, node in self.nodes.items():
            if node.mod_id:
                self.mod_id_index.setdefault(node.mod_id, []).append(nid)
            if node.jarjar_group or node.jarjar_artifact:
                key = f'{node.jarjar_group}:{node.jarjar_artifact}'
                self.jarjar_index.setdefault(key, []).append(nid)

    def _resolve_jarjar_target(self, ref: JarjarRef) -> str | None:
        key = f'{ref.group}:{ref.artifact}'
        candidates = list(self.jarjar_index.get(key, []))
        if not candidates:
            return None
        candidates = [c for c in candidates if c != ref.src_nid]
        if not candidates:
            return None

        def score(nid: str) -> tuple[int, int, str]:
            node = self.nodes[nid]
            if ref.version and node.jarjar_version == ref.version:
                ver_score = 0
            elif ref.version:
                ver_score = (
                    abs(compare_versions(node.jarjar_version, ref.version))
                    if node.jarjar_version
                    else 2
                )
            else:
                ver_score = 1
            return (ver_score, 0 if node.jarjar_version else 1, nid)

        candidates.sort(key=score)
        return candidates[0]

    def _rebuild_clusters(self) -> None:
        self.cluster_members.clear()
        self.cluster_mod_ids.clear()
        self.jarjar_file_edges.clear()
        self.jarjar_file_reverse.clear()

        for nid, node in self.nodes.items():
            root_name = node.root_jar_name()
            self.cluster_members.setdefault(root_name, []).append(nid)
            if node.mod_id:
                self.cluster_mod_ids.setdefault(root_name, set()).add(node.mod_id)

        for ref in self.jarjar_refs:
            src_node = self.nodes.get(ref.src_nid)
            if src_node is None:
                continue
            src_root = src_node.root_jar_name()

            tgt_nid = self._resolve_jarjar_target(ref)
            if tgt_nid is None:
                continue
            tgt_node = self.nodes.get(tgt_nid)
            if tgt_node is None:
                continue
            tgt_root = tgt_node.root_jar_name()

            if src_root == tgt_root:
                continue

            self.jarjar_file_edges.setdefault(src_root, set()).add(tgt_root)
            self.jarjar_file_reverse.setdefault(tgt_root, set()).add(src_root)

    def _rebuild_canonical(self) -> None:
        """同 modId 多节点保留版本最大者；占位 modId 不参与竞争"""
        self.canonical_by_mod_id.clear()
        for mod_id, nids in self.mod_id_index.items():
            if mod_id.startswith(_PLACEHOLDER_MODID_PREFIX):
                continue
            real_nids = [nid for nid in nids if not self.nodes[nid].is_placeholder]
            if not real_nids:
                continue
            best_nid = max(
                real_nids,
                key=lambda nid: (
                    _parse_version(self.nodes[nid].version),
                    self.nodes[nid].node_id,
                ),
            )
            self.canonical_by_mod_id[mod_id] = best_nid

    # endregion

    # region 查询辅助
    def node_by_mod_id(self, mod_id: str) -> ModNode | None:
        nid = self.canonical_by_mod_id.get(mod_id)
        return self.nodes[nid] if nid else None

    def all_mod_ids(self) -> set[str]:
        return set(self.mod_id_index.keys())

    def edges(self) -> list[tuple[str, str | None, Dependency]]:
        result: list[tuple[str, str | None, Dependency]] = []
        for nid, node in self.nodes.items():
            for dep in node.dependencies:
                target_nid = self.canonical_by_mod_id.get(dep.mod_id)
                result.append((nid, target_nid, dep))
        return result

    # endregion

    # region 去重
    def find_duplicate_top_level_jars(self) -> list[tuple[str, ModNode, ModNode]]:
        groups: dict[str, list[ModNode]] = {}
        for nid, node in self.nodes.items():
            if node.is_nested():
                continue
            if not node.mod_id:
                continue
            if node.is_placeholder:
                continue
            groups.setdefault(node.mod_id, []).append(node)

        result: list[tuple[str, ModNode, ModNode]] = []
        for mod_id, nodes in groups.items():
            if len(nodes) <= 1:
                continue
            nodes_sorted = sorted(
                nodes,
                key=lambda n: (_parse_version(n.version), n.jar_path.name),
                reverse=True,
            )
            keeper = nodes_sorted[0]
            for n in nodes_sorted[1:]:
                result.append((mod_id, keeper, n))
        result.sort(key=lambda t: (t[0], t[2].jar_path.name))
        return result

    # endregion

    # region 顶层节点过滤（统一入口）
    def _top_level_nodes(self) -> dict[str, ModNode]:
        """所有非嵌套顶层节点，按 node_id 索引"""
        return {nid: n for nid, n in self.nodes.items() if not n.is_nested()}

    def _filter_top_level(self, candidates: Iterable[ModNode]) -> list[ModNode]:
        """从候选节点中过滤出顶层节点（唯一过滤逻辑）"""
        return [n for n in candidates if not n.is_nested()]

    def _top_level_nodes_by_mod_id(self, mod_id: str) -> list[ModNode]:
        return self._filter_top_level(
            self.nodes[nid] for nid in self.mod_id_index.get(mod_id, [])
        )

    def _top_level_nodes_by_filename(self, filename: str) -> list[ModNode]:
        name = Path(filename).name
        if not name.lower().endswith('.jar'):
            name = name + '.jar'
        return self._filter_top_level(
            node for node in self.nodes.values() if node.jar_path.name == name
        )

    # endregion

    # region prune 目标解析（modId 与文件名合流）
    def resolve_prune_roots(self, target: str) -> tuple[list[ModNode], str]:
        """
        prune 的唯一目标解析入口。

        modId 与文件名不会重复，因此不需要优先级 fallback：
        同时按两种键查找并合并结果，之后统一走 _compute_prune_from_roots。
        返回 (roots, label)；label 仅用于展示来源。
        """
        by_mod = self._top_level_nodes_by_mod_id(target)
        by_file = self._top_level_nodes_by_filename(target)

        merged: list[ModNode] = []
        seen: set[str] = set()
        for n in by_mod + by_file:
            if n.node_id in seen:
                continue
            seen.add(n.node_id)
            merged.append(n)

        if not merged:
            return [], f'{target!r}'

        labels: list[str] = []
        if by_mod:
            labels.append(f'modId={target!r}')
        if by_file:
            labels.append(f'文件={target!r}')
        return merged, ' / '.join(labels)

    # endregion

    # region prune 分析
    def _required_only(self, deps: list[Dependency]) -> list[Dependency]:
        return [d for d in deps if d.type == 'required']

    def _compute_prune_from_roots(
        self, roots: list[ModNode]
    ) -> tuple[list[ModNode], list[tuple[str, ModNode]], list[tuple[str, ModNode]]]:
        if not roots:
            return [], [], []

        top_nodes: dict[str, ModNode] = self._top_level_nodes()
        top_nid_by_name: dict[str, str] = {
            n.jar_path.name: nid for nid, n in top_nodes.items()
        }

        def owner_root_nid(nid: str) -> str | None:
            node = self.nodes.get(nid)
            if node is None:
                return None
            return top_nid_by_name.get(node.root_jar_name())

        forward_required: dict[str, list[tuple[Dependency, str]]] = {}
        reverse_required: dict[str, list[str]] = {}
        for nid, node in self.nodes.items():
            root_nid = owner_root_nid(nid)
            if root_nid is None:
                continue
            for dep in self._required_only(node.dependencies):
                target_nid = self.canonical_by_mod_id.get(dep.mod_id)
                if target_nid is None:
                    continue
                forward_required.setdefault(root_nid, []).append((dep, target_nid))
                reverse_required.setdefault(target_nid, []).append(root_nid)

        jarjar_out: dict[str, set[str]] = {
            k: set(v) for k, v in self.jarjar_file_edges.items()
        }
        jarjar_in: dict[str, set[str]] = {
            k: set(v) for k, v in self.jarjar_file_reverse.items()
        }

        upstream_reasons: list[tuple[str, str]] = []
        downstream_reasons: list[tuple[str, str]] = []

        to_remove: set[str] = {n.node_id for n in roots}

        changed = True
        while changed:
            changed = False

            removed_roots: set[str] = {
                self.nodes[nid].root_jar_name()
                for nid in to_remove
                if nid in self.nodes
            }

            # 向下 required
            for nid, node in top_nodes.items():
                if nid in to_remove:
                    continue
                for dep, target_nid in forward_required.get(nid, []):
                    if target_nid in to_remove:
                        to_remove.add(nid)
                        downstream_reasons.append((nid, target_nid))
                        changed = True
                        break

            # 向下 jarjar（本 jar 的聚类依赖了待删 jar 的聚类）
            for nid, node in top_nodes.items():
                if nid in to_remove:
                    continue
                src_root = node.jar_path.name
                for tgt_root in jarjar_out.get(src_root, set()):
                    if tgt_root in removed_roots:
                        to_remove.add(nid)
                        downstream_reasons.append((nid, f'jarjar:{tgt_root}'))
                        changed = True
                        break

            # 向上 required
            for nid, node in top_nodes.items():
                if nid in to_remove:
                    continue
                owners = set(reverse_required.get(nid, []))
                if not owners:
                    continue
                doomed = [o for o in owners if o in to_remove]
                if not doomed:
                    continue
                if [o for o in owners if o not in to_remove]:
                    continue
                to_remove.add(nid)
                upstream_reasons.append((nid, doomed[0]))
                changed = True

            # 向上 jarjar（本 jar 的聚类只被待删 jar 的聚类依赖）
            for nid, node in top_nodes.items():
                if nid in to_remove:
                    continue
                tgt_root = node.jar_path.name
                src_roots = set(jarjar_in.get(tgt_root, set()))
                if not src_roots:
                    continue
                doomed = [s for s in src_roots if s in removed_roots]
                if not doomed:
                    continue
                if [s for s in src_roots if s not in removed_roots]:
                    continue
                to_remove.add(nid)
                upstream_reasons.append((nid, f'jarjar:{doomed[0]}'))
                changed = True

        targets = sorted(
            (top_nodes[nid] for nid in to_remove if nid in top_nodes),
            key=lambda n: n.jar_path.name,
        )
        upstream_reasons.sort(key=lambda t: (t[0], t[1]))
        downstream_reasons.sort(key=lambda t: (t[0], t[1]))
        return targets, upstream_reasons, downstream_reasons

    def compute_prune(
        self, target: str
    ) -> tuple[list[ModNode], list[tuple[str, ModNode]], list[tuple[str, ModNode]]]:
        """对外唯一 prune 计算入口：解析目标后统一走 _compute_prune_from_roots"""
        roots, _label = self.resolve_prune_roots(target)
        return self._compute_prune_from_roots(roots)

    # endregion

    # region 导出
    def to_dict(self) -> dict:
        return {
            'mods_dir': str(self.mods_dir),
            'canonical_by_mod_id': dict(self.canonical_by_mod_id),
            'jarjar_file_edges': {
                k: sorted(v) for k, v in self.jarjar_file_edges.items()
            },
            'jarjar_refs': [
                {
                    'src_nid': r.src_nid,
                    'group': r.group,
                    'artifact': r.artifact,
                    'version': r.version,
                    'path': r.path,
                }
                for r in self.jarjar_refs
            ],
            'nodes': {
                nid: {
                    'mod_id': n.mod_id,
                    'version': n.version,
                    'name': n.name,
                    'is_placeholder': n.is_placeholder,
                    'jar_path': str(n.jar_path),
                    'inner_path': n.inner_path,
                    'parent': n.parent,
                    'children': n.children,
                    'jarjar': {
                        'group': n.jarjar_group,
                        'artifact': n.jarjar_artifact,
                        'version': n.jarjar_version,
                    },
                    'mod_metas': n.mod_metas,
                    'dependencies': [
                        {
                            'modId': d.mod_id,
                            'type': d.type,
                            'versionRange': d.version_range,
                            'ordering': d.ordering,
                            'side': d.side,
                            'owner': d.owner_mod_id,
                        }
                        for d in n.dependencies
                    ],
                }
                for nid, n in self.nodes.items()
            },
        }

    # endregion


# endregion


# region 去重执行
def run_dedupe(graph: ModDependencyGraph, apply: bool) -> int:
    duplicates = graph.find_duplicate_top_level_jars()

    if not duplicates:
        print('未发现需要去重的顶层 jar。')
        return 0

    print(
        f'发现 {len(duplicates)} 个待删除的重复顶层 jar'
        f'（仅按 modId + 版本号判定，保留每个 modId 的最大版本）：'
    )
    print('-' * 72)

    for mod_id, keeper, remove in duplicates:
        print(f'  [{mod_id}]')
        print(f'    保留: {keeper.jar_path.name}  (v{keeper.version})')
        print(f'    删除: {remove.jar_path.name}  (v{remove.version})')

    print('-' * 72)

    if not apply:
        print('（未加 --apply，未执行删除。加 --apply 参数以真正删除文件。）')
        return 0

    print('开始删除...')
    failed: list[tuple[Path, str]] = []
    for _mod_id, _keeper, remove in duplicates:
        try:
            remove.jar_path.unlink()
            print(f'  已删除: {remove.jar_path.name}')
        except OSError as e:
            failed.append((remove.jar_path, str(e)))
            print(f'  [ERROR] 删除失败 {remove.jar_path.name}: {e}', file=sys.stderr)

    if failed:
        print(f'\n{len(failed)} 个文件删除失败。', file=sys.stderr)
        return 1
    print(f'\n完成，共删除 {len(duplicates)} 个文件。')
    return 0


# endregion


# region prune 执行
def _run_prune_with_roots(
    graph: ModDependencyGraph,
    roots: list[ModNode],
    label: str,
    apply: bool,
) -> int:
    if not roots:
        print(f'未找到 {label} 对应的顶层 jar。')
        return 1

    targets, upstream, downstream = graph._compute_prune_from_roots(roots)
    if not targets:
        print('没有需要删除的文件。')
        return 0

    root_ids = {n.node_id for n in roots}
    up_map: dict[str, list[str]] = {}
    for t_nid, reason in upstream:
        up_map.setdefault(t_nid, []).append(reason)
    down_map: dict[str, list[str]] = {}
    for t_nid, reason in downstream:
        down_map.setdefault(t_nid, []).append(reason)

    print(f'prune {label}，共 {len(targets)} 个顶层 jar 将被删除：')
    print('-' * 72)
    for node in targets:
        kinds: list[str] = []
        if node.node_id in root_ids:
            kinds.append('目标')
        if node.node_id in up_map:
            kinds.append('向上')
        if node.node_id in down_map:
            kinds.append('向下')
        kind_tag = '/'.join(kinds) if kinds else '?'
        print(f'  [{kind_tag}] {node.jar_path.name}  ({node.mod_id}@{node.version})')
        for r in up_map.get(node.node_id, []):
            if r.startswith('jarjar:'):
                print(f'      向上原因: 仅被 {r[len("jarjar:") :]} 的 jarjar 依赖引用')
            else:
                print(f'      向上原因: 仅被 {r} 的 required 依赖引用')
        for r in down_map.get(node.node_id, []):
            if r.startswith('jarjar:'):
                print(f'      向下原因: jarjar 依赖 {r[len("jarjar:") :]}')
            else:
                print(f'      向下原因: required 依赖 {r}')
    print('-' * 72)

    if not apply:
        print('（未加 --apply，未执行删除。加 --apply 参数以真正删除文件。）')
        return 0

    failed: list[tuple[Path, str]] = []
    for node in targets:
        try:
            node.jar_path.unlink()
            print(f'  已删除: {node.jar_path.name}')
        except OSError as e:
            failed.append((node.jar_path, str(e)))
            print(f'  [ERROR] 删除失败 {node.jar_path.name}: {e}', file=sys.stderr)

    if failed:
        print(f'\n{len(failed)} 个文件删除失败。', file=sys.stderr)
        return 1
    print(f'\n完成，共删除 {len(targets)} 个文件。')
    return 0


def run_prune(graph: ModDependencyGraph, target: str, apply: bool) -> int:
    """CLI 层：解析入口与计算路径完全合流"""
    roots, label = graph.resolve_prune_roots(target)
    return _run_prune_with_roots(graph, roots, label, apply)


# endregion


# region CLI / 演示
def _print_summary(graph: ModDependencyGraph) -> None:
    print(f'发现 {len(graph.nodes)} 个节点，{len(graph.mod_id_index)} 个不同 modId')
    print(f'jarjar 聚类：{len(graph.cluster_members)} 个顶层 jar')
    if graph.jarjar_file_edges:
        print('jarjar 有向文件级依赖：')
        for src, dsts in sorted(graph.jarjar_file_edges.items()):
            for dst in sorted(dsts):
                print(f'  {src} -> {dst}')
    print('-' * 60)
    for nid, node in sorted(
        graph.nodes.items(), key=lambda kv: (kv[1].mod_id or '', kv[0])
    ):
        parent_tag = f' (in {node.parent})' if node.parent else ''
        tags: list[str] = []
        if node.is_placeholder:
            tags.append('占位')
        if node.mod_id and not node.is_placeholder:
            canon = graph.canonical_by_mod_id.get(node.mod_id)
            if canon == nid:
                tags.append('承接')
            else:
                tags.append(f'同 modId 非最大版本, 承接方={canon}')
        tag_str = f' [{", ".join(tags)}]' if tags else ''
        print(
            f'  {node.mod_id or "(no-id)"}@{node.version}  [{nid}]{parent_tag}{tag_str}'
        )
        for dep in node.dependencies:
            target_nid = graph.canonical_by_mod_id.get(dep.mod_id)
            exists = '✓' if target_nid else '✗'
            print(f'      -> {exists} {dep.mod_id} [{dep.type}] {dep.version_range}')
        if node.children:
            print(f'      jarjar: {len(node.children)} 个嵌套 jar')


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(
            f'用法: {argv[0]} <mods目录> [--json out.json] '
            f'[--dedupe] [--prune <modId或文件名>] [--apply]',
            file=sys.stderr,
        )
        return 1

    mods_dir = Path(argv[1])
    out_json: Path | None = None
    if '--json' in argv:
        i = argv.index('--json')
        if i + 1 < len(argv):
            out_json = Path(argv[i + 1])

    do_dedupe = '--dedupe' in argv
    apply = '--apply' in argv

    prune_target: str | None = None
    if '--prune' in argv:
        i = argv.index('--prune')
        if i + 1 >= len(argv):
            print('错误：--prune 需要一个 modId 或文件名参数', file=sys.stderr)
            return 1
        prune_target = argv[i + 1]

    if do_dedupe and prune_target is not None:
        print('错误：--dedupe 与 --prune 不能同时使用', file=sys.stderr)
        return 1

    graph = ModDependencyGraph(mods_dir)
    graph.build()

    if prune_target is not None:
        return run_prune(graph, prune_target, apply)

    if do_dedupe:
        return run_dedupe(graph, apply)

    _print_summary(graph)
    if out_json:
        out_json.write_text(
            json.dumps(graph.to_dict(), ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        print(f'\n已导出 JSON: {out_json}')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
# endregion
