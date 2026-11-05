# setup_git_account.sh, verify_hooks.sh, setup_agent_account.sh의 컨테이너 예행. 사용법은 rehearse.sh 머리말.
# 저장소를 이미지에 넣지 않는다. 실행할 때 git archive로 받으므로 커밋된 내용만 들어온다.
FROM ubuntu:26.04

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates curl git iproute2 openssh-client openssh-server python3 sudo \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://github.com/astral-sh/uv/releases/download/0.13.1/uv-x86_64-unknown-linux-gnu.tar.gz \
    | tar xz -C /opt

# 컨테이너에는 CAP_AUDIT_CONTROL이 없어 이 모듈이 SSH 로그인을 끊을 수 있다. 이 이미지에서만 바꾼다.
RUN sed -i -E 's/^session\s+required\s+pam_loginuid\.so/session optional pam_loginuid.so/' /etc/pam.d/sshd

ENV AOS_REHEARSAL=1
CMD ["sh", "-c", "mkdir /src && tar xf - -C /src && exec sh /src/scripts/ci/rehearse.sh"]
