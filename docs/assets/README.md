# Project image provenance

## Branching-route mark

[route.svg](route.svg) is agroute's project mark, used in the repository README and
documentation homepage. One input connects to three first-level branches. Only the
middle branch splits into three more; the outer two remain terminal, giving the
mark a tree-like silhouette. The nodes represent choices among routes rather than
labels for specific providers.

The SVG was authored directly by Codex on 2026-11-14 following the user's choice of
a branching-route symbol in the same geometric black-and-white style as howhard.
The artwork uses exactly two colors: solid black (`#000000`) and solid white
(`#ffffff`). It has no shading, gradients, texture, fonts, embedded raster image
or external dependencies. No third-party artwork was used.

The source has a 512 by 512 view box, a 17-unit uniform line and six circular endpoints
of radius 22. Smooth curves connect the outer branches to the trunk and the three
upper branches to the middle stem.
The plain white background keeps the black mark legible in light and dark interfaces.
Browsers may antialias edges; the vector artwork itself defines only the two colors.

The SVG's SHA-256 checksum is
`dce7301c1371069c081f54a0c4981d4553e6158dbbc4ca1621efffe85d491e55`.

[Issue #48](https://github.com/xu-hao/agroute/issues/48) tracks the branching-route
mark and documentation organization.

[Issue #52](https://github.com/xu-hao/agroute/issues/52) tracks extending the mark
to two branching levels while preserving its geometric style, line weight and two colors.

[Issue #54](https://github.com/xu-hao/agroute/issues/54) tracks restoring the three
first-level branches and adding a three-way split only to the middle branch.

[Issue #56](https://github.com/xu-hao/agroute/issues/56) tracks removing the dot
midway up the central trunk while retaining the paths and endpoint dots.

## Agent states diagram

[agent-states.svg](agent-states.svg) shows the states of an agent and how it moves between them, next to
their descriptions in [Routing and storage contracts](../reference.md). Claude drew it on 2026-12-25 for
issue #353. Its colors are black (`#000000`), white (`#ffffff`), blue (`#0b2bc4`, the working state) and
red (`#b00d0d`, ended without a grade). Each box carries its name, so the diagram reads the same in black
and white. It has no gradients, embedded raster images or external dependencies.

The SVG's SHA-256 checksum is
`6ec95a8781d68a0356d6e6004c28f26f17f499f62e10a7f31c3f516039c6caa1`.

[Issue #353](https://github.com/xu-hao/agroute/issues/353) tracks the states and this diagram.
