# ---------------------------------------------------------------------------
# Frontend Dockerfile — multi-stage (dev + production)
# ---------------------------------------------------------------------------

# --- Dependencies stage: install node_modules ------------------------------
FROM node:26-alpine AS deps

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci

# --- Development (default target for docker compose) -----------------------
FROM node:26-alpine AS dev

WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .

EXPOSE 3000
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0", "--port", "3000"]

# --- Build stage: produce static assets -----------------------------------
FROM node:26-alpine AS build

ARG VITE_APP_VERSION=dev
ENV VITE_APP_VERSION=$VITE_APP_VERSION

WORKDIR /app
COPY --from=deps /app/node_modules ./node_modules
COPY . .
RUN npm run build

# --- Production: serve static files with nginx (non-root) -----------------
#
# nginxinc/nginx-unprivileged is the stock nginx image rebuilt to run as an unprivileged user
# (uid 101) with its pid, cache and temp paths under locations a non-root process can write.
# Use the upstream Debian runtime: Alpine 3.24's ARM64 package index was still
# serving the affected BusyBox build after the fixed amd64 packages landed.
FROM nginxinc/nginx-unprivileged:trixie@sha256:09b0d3eda2aa592d2487f284519419015cab010d7df16cd0fe224b585fc60eb6 AS production

# Patch OS packages at build time. Keep wget for existing Compose healthchecks,
# including copies from releases where the Alpine image provided it via BusyBox.
USER root
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends wget \
    && rm -rf /var/lib/apt/lists/*

COPY --from=build /app/dist /usr/share/nginx/html
# Use the nginx image's own envsubst-on-templates entrypoint to render the complete nginx config
# into /tmp at startup. That is the only writable location under the production read-only root
# filesystem, and Nginx is started explicitly with the rendered config.
COPY nginx.conf /etc/nginx/templates/nginx.conf.template
ENV NGINX_ENVSUBST_OUTPUT_DIR=/tmp
RUN rm -f /etc/nginx/conf.d/default.conf \
    && chown -R 101:101 /usr/share/nginx/html

# Back to the unprivileged user the base image ships. Everything at runtime runs as uid 101.
USER 101

EXPOSE 3000
CMD ["nginx", "-c", "/tmp/nginx.conf", "-g", "daemon off;"]
