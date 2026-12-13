# Design sources

Use the [reference](../../reference.md) for the public interface and the
[design index](../README.md) for the requirements that apply to planned work.
The sources below are frozen proposals. Their names, code sketches and
measurements do not describe the release.

| Topic | Source | SHA-256 of the source file |
|---|---|---|
| [Network layer](network-layer-r17.md) | [Original document](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/network-layer-r17.md) | `45a5f1f5d3ab98da001dd212dfcb05610847a959316968bb2a62585ae7775b3a` |
| [Open/R and BGP](protocols-r8.md) | [Original document](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/protocols-r8.md) | `40c63a2e79efd8831a181903d14b42d325a72ddb1e787d4a52c3cf511c5b3c6c` |
| [Route policy](routing-policy-r4.md) | [Original document](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/routing-policy-r4.md) | `7a5ff447664f7ba03fa158520c0802b883a691b05468bb52efc3a91a3dec3bb9` |
| [Policy validation](routing-policy-reviews.md) | [Original document](https://github.com/networmix/NetLab-Sim/blob/4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b/docs/design/archive/routing-policy-reviews.md) | `95783a8bfe848698099ab34c18a74d784782f95d0f753d1bd189e4c1f5dd2ac1` |

The links point to the source files in Git. To check a digest in a clone
with the repository history, run this command from the repository root,
substituting the desired filename.

```bash
git show 4da1a032bed0eb681bd46b7c73a0ff5e44d47a6b:docs/design/archive/protocols-r8.md | shasum -a 256
```
