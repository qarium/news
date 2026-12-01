# Pipeline image: the goga runner plus ffmpeg, which the audio stage needs for the
# music bed under the narration (speechify.py looks for ffmpeg in PATH).
#
#   docker build -f .goga/Dockerfile -t news-goga:2.1 .      (context: the project root)
#
# .goga/config.yml points `image` at this tag. The tag is local-only: do not run
# `goga pipeline -u/--update` with it unless the image is pushed to a registry.
FROM qarium/goga-python-3.14:2.1

USER root

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

USER goga
