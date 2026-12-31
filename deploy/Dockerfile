FROM ubuntu:22.04
COPY packages.sh first-version.sh /opt/
RUN bash /opt/packages.sh && rm -rf /var/lib/apt/lists/*
USER runner
WORKDIR /home/runner/uclibc-ci
VOLUME /home/runner/uclibc-ci
ENV PYTHONDONTWRITEBYTECODE=1
# Der Worker endet, wenn er eine neue Fassung geholt hat. Läufe überleben das,
# denn der Container bleibt.
CMD ["bash", "-c", "trap 'kill $p; wait $p; exit' TERM INT; bash /opt/first-version.sh .; while :; do current/worker & p=$!; wait $p; sleep 2; done"]
