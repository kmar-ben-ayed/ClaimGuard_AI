# ClaimGuard web app: built with Vite, served by an unprivileged nginx. Built by the root docker-compose.yml.
# Base images are pinned by digest (security plan Phase 6): a rebuild uses exactly these bytes.
FROM node:22-alpine@sha256:fe4f6d74e20370acb04ad889077d14d0f64a9c8ea6a42bc60cddf1e844699914 AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY . .
# Where the browser reaches the API (baked into the build).
ARG VITE_API_BASE_URL=http://localhost:8000
ENV VITE_API_BASE_URL=$VITE_API_BASE_URL
RUN npm run build

# nginx 1.30 (the stable line), running as an ordinary user on port 8080: no root process in the container.
FROM nginxinc/nginx-unprivileged:1.30-alpine@sha256:f5116ed4606f3eb015dd4a8e28cb9b351476dc0ad4bc6e9f93b19cec130cdf03
# The published image can lag behind Alpine's security fixes: apply them at build time (the CI image
# scan fails on any fixable high or critical issue), then go back to the unprivileged user.
USER root
RUN apk upgrade --no-cache
USER 101
COPY nginx.conf.template /etc/nginx/templates/default.conf.template
COPY --from=build /app/dist /usr/share/nginx/html
ENV CG_API_ORIGIN=http://localhost:8000
ENV CG_API_WS_ORIGIN=ws://localhost:8000
EXPOSE 8080
