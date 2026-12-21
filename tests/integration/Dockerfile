# Environment the integration tests run in: a Docker daemon of its own, so that
# they can use Surek's fixed names (the `surek` network, the `surek-system`
# project) without touching anything on the machine running them.
FROM docker:29-dind

RUN apk add --no-cache bash
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/venv UV_LINK_MODE=copy UV_PYTHON_INSTALL_DIR=/opt/python
RUN uv python install 3.12

# Tests run as an ordinary user who may use Docker, like on a real server, so that
# they notice when Surek cannot handle files owned by containers or by root.
RUN adduser -D -u 1000 surek && addgroup surek docker
