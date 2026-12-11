from collections import defaultdict
from itertools import accumulate, permutations


SPLIT_NAMES = ("train", "validation", "test")
DEFAULT_SPLIT_PERCENTAGES = (70, 20, 10)


def split_groups(samples):
    """group crops connected by shared pixels, trees or null sampling polygons."""
    parents = list(range(len(samples)))

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    def join(a, b):
        parents[root(b)] = root(a)

    seen, active = {}, []
    for i in sorted(range(len(samples)), key=lambda n: samples[n]["window"][0]):
        sample = samples[i]
        x, y, width, height = sample["window"]
        # windows that meet only at a pixel boundary share no source pixels
        active = [j for j in active
                  if samples[j]["window"][0] + samples[j]["window"][2] > x]
        for j in active:
            _, other_y, _, other_height = samples[j]["window"]
            if y < other_y + other_height and other_y < y + height:
                join(i, j)
        active.append(i)

        links = (label for _, label in sample["nearby"]) if "nearby" in sample else sample.get("annotations", ())
        keys = [("tree", link["tree_id"]) for link in links]
        if sample.get("target_tree_id"):
            keys.append(("tree", sample["target_tree_id"]))
        if "region_id" in sample:
            keys.append(("region", sample["region_id"]))
        for key in keys:
            if key in seen:
                join(i, seen[key])
            else:
                seen[key] = i

    return [f"group_{root(i):06d}" for i in range(len(samples))]


def assign_geographic_splits(samples, percentages, run_name):
    """assign whole groups to geographic bands, targeting percentages of crops."""
    if not samples:
        return
    groups = defaultdict(list)
    for sample, group in zip(samples, split_groups(samples)):
        sample["split_group"] = f"{run_name}_{group}"
        groups[group].append(sample)

    centers = {}
    for group, members in groups.items():
        windows = [sample["window"] for sample in members]
        centers[group] = tuple(
            sum(w[axis] + w[axis + 2] / 2 for w in windows) / len(windows)
            for axis in (0, 1)
        )
    xs, ys = zip(*centers.values())
    axis = 0 if max(xs) - min(xs) >= max(ys) - min(ys) else 1
    ordered = sorted(groups, key=lambda g: (centers[g][axis], centers[g][1 - axis]))
    counts = list(accumulate((len(groups[g]) for g in ordered), initial=0))

    targets = {name: len(samples) * pct / 100 for name, pct in zip(SPLIT_NAMES, percentages) if pct > 0}
    # when groups are scarce, fill the largest requested splits first
    enabled = sorted(targets, key=targets.get, reverse=True)[:len(ordered)]
    best_error = float("inf")
    # try each geographic order so a large group at either end can belong to any split
    for order in permutations(enabled):
        cuts = [0]
        for index, name in enumerate(order[:-1], start=1):
            last = len(ordered) - (len(order) - index)
            goal = counts[cuts[-1]] + targets[name]
            cuts.append(min(range(cuts[-1] + 1, last + 1), key=lambda i: abs(counts[i] - goal)))
        cuts.append(len(ordered))
        blocks = list(zip(order, cuts, cuts[1:]))
        error = sum((counts[end] - counts[start] - targets[name]) ** 2 for name, start, end in blocks)
        if error < best_error:
            best_error, best_blocks = error, blocks

    for name, start, end in best_blocks:
        for group in ordered[start:end]:
            for sample in groups[group]:
                sample["split"] = name
