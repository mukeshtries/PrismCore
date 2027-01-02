"""What is known about a run before it starts."""

from .search import Tree


def preview(cfg):
    """The tracks, the calls before the first round, and the budget that then decides how many rounds follow."""
    tree = Tree(cfg)
    return dict(
        k=cfg.k,
        depth=cfg.depth,
        tracks=len(tree.leaves),
        calls=dict(recon=1, root=int(bool(tree.nodes)), group=max(0, len(tree.nodes) - 1)),
        tokens=cfg.tokens,
    )
