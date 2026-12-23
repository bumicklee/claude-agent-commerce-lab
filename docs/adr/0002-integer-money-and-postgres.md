# ADR 0002: 금액은 정수, DB는 PostgreSQL

상태: 채택

## 배경

금액 계산의 오차, 동시에 들어오는 참여와 결제, 코드의 실수로 틀린 데이터가 저장되는 일을 막아야 한다.

## 결정

금액은 원 단위 정수로만 다룬다. PostgreSQL의 행 잠금, CHECK, 부분 유일 인덱스, 트리거로 규칙을 DB에서 한 번 더 지킨다. ORM 없이 SQL을 직접 쓴다. 격리 수준은 READ COMMITTED, 잠금 순서는 한 방향.

## 버린 대안

- SQLite: 설치는 쉽지만 행 잠금과 동시성 테스트를 할 수 없다
- ORM: 잠금과 제약이 코드에서 보이지 않는다. 수업에서는 SQL이 보이는 편이 낫다
- SERIALIZABLE: 모든 호출에 재시도가 필요하다

## 결과와 남는 일

수강생이 PostgreSQL을 띄워야 한다. v0은 DB 없이 돌게 했고, `make db-up`은 Docker가 없으면 이 PC의 PostgreSQL 실행 파일로 띄운다. 기획 문서의 「SQLite 대체」는 넣지 않았다.
