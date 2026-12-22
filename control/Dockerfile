FROM golang:1.26-bookworm AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -ldflags="-s -w" -o /control .

FROM scratch
COPY --from=build /control /control
USER 65532:65532
ENTRYPOINT ["/control"]
