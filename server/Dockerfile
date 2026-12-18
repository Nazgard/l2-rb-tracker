# syntax=docker/dockerfile:1
# Сборка: docker build -t rb-tracker-server server/
FROM golang:1.27-alpine AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
# modernc sqlite — чистый Go, cgo не нужен -> статический бинарник
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/rb-server ./cmd/server \
 && mkdir /out/data

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/rb-server /rb-server
COPY --from=build --chown=nonroot:nonroot /out/data /data
ENV RB_LISTEN=0.0.0.0:8080 \
    RB_DB=/data/rb.db
# RB_INGEST_KEYS обязателен: -e RB_INGEST_KEYS=home-pc:<токен не короче 16 символов>
VOLUME /data
EXPOSE 8080
USER nonroot
ENTRYPOINT ["/rb-server"]
