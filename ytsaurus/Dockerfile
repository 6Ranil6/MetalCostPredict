FROM ghcr.io/ytsaurus/local@sha256:6f0991f7c85b4824bebead742fa4d752c3508532c013ffcb778a1b14c0b50b22

ENV YT_FORCE_IPV4=1 YT_FORCE_IPV6=0 YT_USE_HOSTS=0 YT_LOCAL_ROOT_PATH=/var/lib/yt/cluster

CMD ["--id", "metal-prices", "--fqdn", "ytsaurus", "--node-count", "1", "--scheduler-count", "0", \
     "--rpc-proxy-count", "0", "--queue-agent-count", "0", "--forbid-chunk-storage-in-tmpfs", \
     "--address-resolver-config", "{enable_ipv4=%true;enable_ipv6=%false;}", \
     "--enable-logging-compression", "--log-compression-method", "zstd", \
     "--master-config", "{logging={writers={info-master-0-0={rotation_policy={max_segment_size=67108864;max_total_size_to_keep=268435456}}}}}", \
     "--node-config", "{logging={writers={info-node-0={rotation_policy={max_segment_size=67108864;max_total_size_to_keep=268435456}}}}}", \
     "--proxy-config", "{logging={writers={info-http-proxy-0={rotation_policy={max_segment_size=67108864;max_total_size_to_keep=268435456}}}}}"]
