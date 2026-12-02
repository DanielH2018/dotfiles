# The homelab's artifacts pod runs this image; workstations run the same modules through
# serve-artifacts.sh. Stdlib only, so the image is the base plus the five modules.
FROM python:3.15-alpine@sha256:0f9552bb28711333da16915ec146f5e6bb44a7fdac9ced15dc17c2e0206346dd

LABEL org.opencontainers.image.source="https://github.com/DanielH2018/dotfiles"
LABEL org.opencontainers.image.description="Claude Code artifact browser"

WORKDIR /app
COPY _gui_html.py _page_scripts.py artifact_meta.py artifact_server.py host_guard.py ./

# A container listening on its own loopback is unreachable, so the image binds every
# interface. ARTIFACTS_ALLOWED_ORIGINS still defaults to loopback: whoever runs the image
# names the hosts it answers to.
ENV ARTIFACTS_BIND=0.0.0.0 \
    ARTIFACTS_PORT=8080 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

USER 65534:65534
EXPOSE 8080
ENTRYPOINT ["python3", "/app/artifact_server.py"]
