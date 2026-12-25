# 티스토리 방문 기록

블로그에 누가 들어올 때마다 IP · 시간 · 지역 · 본 글 · 유입 경로 · 기기를 적고, 비밀번호 걸린 페이지에서 봄. 디스코드 봇과는 상관없는 별도 앱 (Vercel + Upstash Redis).

## 설치

1. [Vercel 에 새로 만들기](https://vercel.com/new/clone?repository-url=https%3A%2F%2Fgithub.com%2Fs2ndrome%2Fdiscord%2Ftree%2Fmain%2Fvisitlog&project-name=visitlog&repository-name=visitlog&env=ADMIN_PASSWORD,BLOG_URL) → 이 폴더만 내 GitHub 의 새 저장소로 복사됨. 환경 변수 두 개를 넣고 Deploy
   - `ADMIN_PASSWORD`: 관리 페이지 비밀번호 (8자 이상, 다른 데서 안 쓰는 긴 것)
   - `BLOG_URL`: 블로그 주소, 예) `https://내블로그.tistory.com` . 여러 개면 쉼표로 `https://a.tistory.com,https://b.tistory.com` (블로그마다 4번의 같은 코드를 넣음)
2. Vercel 프로젝트 → **Storage** → **Upstash for Redis** 를 만들어 이 프로젝트에 연결
3. **Deployments** → 맨 위 배포의 ⋯ → **Redeploy** (DB 연결이 적용됨)
4. 티스토리 관리자 → 꾸미기 → 스킨 편집 → html 편집 → `</body>` 바로 위에 넣고 적용

   ```html
   <script async src="https://내프로젝트.vercel.app/t.js"></script>
   ```
5. 블로그를 한 번 열고, `https://내프로젝트.vercel.app` 에서 기록 확인

모바일 `/m` 주소에서는 스킨 코드가 안 돌 수 있음 → 반응형 스킨을 쓰고 티스토리 모바일웹 자동 연결을 끄기.

## 알아 둘 것

- **내 방문 빼기**: 블로그 주소 뒤에 `?visitlog=off` 를 붙여 한 번 열기 (브라우저마다). 다시 기록하려면 `?visitlog=on`
- 30일이 지나면 저절로 지움. 최대 2만 개까지 두고 넘으면 오래된 것부터 지움
- 알려진 봇은 안 적음. 한 IP 는 1분에 60번까지만 적음
- 비밀번호를 바꾸고 다시 배포하면 로그인해 둔 기기도 전부 풀림
- IP 는 개인정보일 수 있으니 블로그에 안내를 적어 둘 것. 예) "접속 통계와 보안을 위해 IP 주소, 접속 시간, 본 글, 유입 경로, 기기 정보를 수집하며 30일 뒤 삭제합니다."
