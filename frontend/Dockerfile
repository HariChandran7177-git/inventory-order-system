# ==============================================================================
# Frontend Multi-Stage Dockerfile (React + Vite + Nginx)
# Stage 1: Build static distribution
# Stage 2: High-performance, lightweight Nginx static web server with SPA routing
# ==============================================================================

# Stage 1: Build static assets
FROM node:20-alpine AS builder

WORKDIR /app

COPY package*.json ./
RUN npm ci || npm install

COPY . .

# Build-time environment arguments (defaults match local host exposed ports)
ARG VITE_API_URL=http://localhost:8000
ARG VITE_PAYMENT_API_URL=http://localhost:8001
ENV VITE_API_URL=$VITE_API_URL \
    VITE_PAYMENT_API_URL=$VITE_PAYMENT_API_URL

RUN npm run build

# Stage 2: Serve via Nginx
FROM nginx:1.27-alpine

# Copy built static files
COPY --from=builder /app/dist /usr/share/nginx/html

# Configure Nginx to listen on port 3000 with SPA fallback (try_files)
RUN echo 'server { \
    listen 3000; \
    server_name localhost; \
    location / { \
        root /usr/share/nginx/html; \
        index index.html index.htm; \
        try_files $uri $uri/ /index.html; \
    } \
    error_page 500 502 503 504 /50x.html; \
    location = /50x.html { \
        root /usr/share/nginx/html; \
    } \
}' > /etc/nginx/conf.d/default.conf

EXPOSE 3000

HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=3 \
  CMD wget --quiet --spider http://localhost:3000/ || exit 1

CMD ["nginx", "-g", "daemon off;"]
