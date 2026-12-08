import os, shutil, datetime
from YukkuriC.files import wrap_folder


def confirm_and_delete(to_delete, onFinish=exit):
    for f in to_delete:
        print('TO DELETE:', f)

    if not to_delete:
        return onFinish()

    while 1:
        try:
            flag = input('Sure? (Y/n): ')[0].lower()
        except:
            continue
        if flag == 'y':
            for f in to_delete:
                if os.path.isdir(f):
                    shutil.rmtree(f)
                else:
                    os.remove(f)
        return onFinish()


def prune_expired(path, ttl, base):
    expired = []
    for f in os.listdir(path):
        f = os.path.join(path, f)
        if datetime.datetime.fromtimestamp(os.path.getmtime(f)) < base - ttl:
            expired.append(f)
    return expired


def prune_astral_sorcery(
    root,
    keep_focal_points,
    rock_crystal_ttl,
    onFinish=exit,
):
    root = wrap_folder(root)
    os.chdir(root)

    to_delete = []

    for sub in os.listdir('astralsorcery'):
        sub = os.path.join('astralsorcery', sub)
        if not os.path.isdir(sub):
            continue
        for f in os.listdir(sub):
            if f.endswith('-Backup'):
                to_delete.append(os.path.join(sub, f))

    focal = os.path.join('astralsorcery', 'DIM_minecraft_overworld', 'focal_points')
    keep = {f'focal_points_{x}_{y}.dat' for x, y in keep_focal_points}
    for f in os.listdir(focal):
        if f not in keep:
            to_delete.append(os.path.join(focal, f))

    rock = os.path.join('astralsorcery', 'DIM_minecraft_overworld', 'rock_crystals')
    base = datetime.datetime.fromtimestamp(os.path.getmtime('level.dat'))
    to_delete.extend(prune_expired(rock, rock_crystal_ttl, base))

    return confirm_and_delete(to_delete, onFinish)


def do_prune(
    root,
    prune_sub=['region', 'poi', 'entities'],
    prune_xlim=[-1, 0],
    prune_ylim=[-1, 0],
    dim_roots_base=['.', 'DIM-1', 'DIM1'],
    prune_custom_dims=True,
    blacklist=[],
    onFinish=exit,
):
    root = wrap_folder(root)
    os.chdir(root)

    blacklist = [os.path.normcase(os.path.normpath(p)) for p in blacklist]

    prune_lims = set()
    for i in range(prune_xlim[0], prune_xlim[1] + 1):
        for j in range(prune_ylim[0], prune_ylim[1] + 1):
            prune_lims.add(f'r.{i}.{j}.mca')

    dim_roots = [*dim_roots_base]
    if prune_custom_dims:
        for sub1 in os.listdir('dimensions'):
            sub1 = os.path.join('dimensions', sub1)
            if not os.path.isdir(sub1):
                continue
            for sub2 in os.listdir(sub1):
                sub2 = os.path.join(sub1, sub2)
                if not os.path.isdir(sub2):
                    continue
                dim_roots.append(sub2)

    to_delete = []
    for dim in dim_roots:
        if os.path.normcase(os.path.normpath(dim)) in blacklist:
            continue
        for sub in prune_sub:
            sub = os.path.join(dim, sub)
            if not os.path.isdir(sub):
                continue
            for f in os.listdir(sub):
                if f in prune_lims:
                    continue
                to_delete.append(os.path.relpath(os.path.join(sub, f), '.'))

    return confirm_and_delete(to_delete, onFinish)


__all__ = ['do_prune', 'prune_astral_sorcery', 'prune_expired', 'confirm_and_delete']
