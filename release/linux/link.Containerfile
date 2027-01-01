# Joins the compiled parts into one static Linux program.
FROM docker.io/library/alpine:3.22
RUN apk add --no-cache gcc musl-dev
