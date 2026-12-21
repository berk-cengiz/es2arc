# MinIO yerel imajı: MinIO topluluk Docker imajları artık yayımlanmadığı için
# resmi kaynak koddan, sabit RELEASE etiketleriyle derlenir. Go imajı yalnızca derleme aşamasındadır.
ARG MINIO_RELEASE=RELEASE.2025-10-15T17-29-55Z
ARG MC_RELEASE=RELEASE.2025-08-13T08-35-41Z

FROM golang:1.24-alpine AS build
ARG MINIO_RELEASE
ARG MC_RELEASE
RUN apk add --no-cache git
ENV CGO_ENABLED=0
WORKDIR /src
# Sürüm bilgisi resmi derleme betiğindeki gibi ldflags ile gömülür (ör. `minio --version`).
RUN git clone --depth 1 --branch "${MINIO_RELEASE}" https://github.com/minio/minio.git minio \
 && cd minio \
 && VERSION="$(echo "${MINIO_RELEASE#RELEASE.}" | sed -E 's/T([0-9]{2})-([0-9]{2})-([0-9]{2})Z/T\1:\2:\3Z/')" \
 && go build -trimpath -o /out/minio \
      -ldflags "-s -w -X github.com/minio/minio/cmd.Version=${VERSION} -X github.com/minio/minio/cmd.ReleaseTag=${MINIO_RELEASE} -X github.com/minio/minio/cmd.CommitID=$(git rev-parse HEAD)" .
RUN git clone --depth 1 --branch "${MC_RELEASE}" https://github.com/minio/mc.git mc \
 && cd mc && go build -trimpath -o /out/mc .

FROM alpine:3.21
ARG MINIO_RELEASE
LABEL org.opencontainers.image.title="es2arc-minio" \
      org.opencontainers.image.version="${MINIO_RELEASE}" \
      org.opencontainers.image.source="https://github.com/minio/minio"
RUN apk add --no-cache ca-certificates
COPY --from=build /out/minio /usr/bin/minio
COPY --from=build /out/mc /usr/bin/mc
EXPOSE 9000 9001
VOLUME ["/data"]
ENTRYPOINT ["minio"]
CMD ["server", "/data", "--console-address", ":9001"]
