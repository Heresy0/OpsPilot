FROM golang:1.26-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends openssh-server && mkdir -p /run/sshd && useradd -m tunnel && passwd -d tunnel && rm /etc/ssh/ssh_host_*
CMD ["sh", "-ec", "ssh-keygen -A && exec /usr/sbin/sshd -D -e -f /lab/sshd_config"]
