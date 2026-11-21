# Source and environment provenance

The NetHack v4 experiment code was extracted from HarmanDotpy/harness_scaling_laws,
branch nethack-v4-yippee-native-20260921, commit
132107ca3f875dec447985a04f3e00e58a0aab99. See docs/upstream_provenance.json for
the original file hashes and documented extraction changes.

The frozen expert guide was recovered from the user's archived paper experiment;
assets/guide_provenance.json records its hash. It is not downloaded from a new
or unpinned guide at runtime.

The Docker build fetches BALROG-ai/nle at the explicit source commit in the
Dockerfile. NLE, NetHack, Python, Gym and other external dependencies retain
their respective licenses. This repository does not replace or relicense
those upstream components. See their source repositories and built image for
their license notices.
