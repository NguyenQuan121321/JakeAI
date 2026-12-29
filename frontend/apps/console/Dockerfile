# ==============================================================================
# Stage 1: Build @jakeai/console SPA
# ==============================================================================
FROM node:22-alpine AS builder

WORKDIR /app

ARG VITE_API_BASE_URL=""
ARG VITE_AUTH_BASE_URL=""
ENV VITE_API_BASE_URL=${VITE_API_BASE_URL} \
    VITE_AUTH_BASE_URL=${VITE_AUTH_BASE_URL}

COPY package.json package-lock.json ./
RUN npm ci

COPY . .
RUN npm run build

# ==============================================================================
# Stage 2: Unprivileged Static Runtime
# ==============================================================================
FROM nginxinc/nginx-unprivileged:1.27-alpine AS runner

USER root
RUN apk update && apk upgrade --no-cache

COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist /usr/share/nginx/html

USER 101

EXPOSE 8080

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -qO- http://127.0.0.1:8080/healthz || exit 1

CMD ["nginx", "-g", "daemon off;"]
