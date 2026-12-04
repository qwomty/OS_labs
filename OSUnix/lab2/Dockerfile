FROM alpine:3.22

WORKDIR /app

COPY worker.sh /app/worker.sh
RUN chmod +x /app/worker.sh && mkdir -p /data

ENV DATA_DIR=/data

CMD ["/app/worker.sh"]