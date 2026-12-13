import { useOutletContext } from "react-router-dom";
import { postJson } from "../../api/client";
import useApi, { POLL_MS } from "../../hooks/useApi";
import { AgentLayout, ArtHead, Before, Composer, Decide, Log, Sheet, useAction } from "../../components/agent/Agent";
import Button from "../../components/button/Button";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Icon from "../../components/icon/Icon";
import Loading from "../../components/loading/Loading";
import styles from "./AgentPages.module.css";

const nameOf = (path) => path.split("/").filter(Boolean).pop();

// A03 개발: 기술 명세와 바뀐 파일을 보며 고칠 내용을 말한다. 코드는 GitHub에서 본다
export default function CodePage() {
  const { project, reloadProject, run, reloadRun } = useOutletContext();
  const [, error, data, reload] = useApi(`/projects/${project.id}/agents/A03`, POLL_MS);
  const refresh = () => Promise.all([reload(), reloadProject(), reloadRun()]);
  const [busy, actionError, act] = useAction(refresh);

  if (!data) return <div className={styles.message}>{error ? <ErrorBox error={error} /> : <Loading />}</div>;

  const extra = data.out_of_plan.map((f) => f.path); // G3에 올라온 계획 밖 파일
  // refused: 개발 에이전트가 쓰려다 막혀 커밋에 없는 파일, changed: 계획에 없던 파일이 실제로 바뀜
  const extraLabel = data.out_of_plan_kind === "refused" ? "계획 밖이라 쓰지 않은 파일" : "계획에 없던 변경";
  const changed = data.files.filter((f) => f.changed).map((f) => f.path);
  const { ask } = run;
  const working = run.status === "running" && run.current_step === "A03";
  // 재배포 실행은 같은 커밋을 다시 올릴 뿐이라 A03에 고칠 것을 요청할 수 없다 (서버도 거부한다)
  const canAsk = ["G3", "G4"].includes(ask?.kind) && project.roles.includes("developer") && !run.redeploy;

  const side = (
    <>
      <Log
        messages={data.messages}
        refs={changed.map(nameOf)}
        empty="화면을 승인하면 개발을 시작합니다."
        working={working && "코드를 쓰고 있습니다"}
      />
      <ErrorBox error={actionError} />
      {canAsk && (
        <Composer
          placeholder="고칠 내용을 입력하세요"
          disabled={busy}
          maxLength={1000}
          onSend={(body) => act(() => postJson(`/projects/${project.id}/agents/A03/messages`, { body }))}
        />
      )}
      <Decide
        agent="A03"
        project={project}
        run={run}
        reload={refresh}
        note={extra.length > 0 && `${extraLabel}: ${extra.map(nameOf).join(", ")}`}
      >
        <Button
          block
          className={styles.main}
          disabled={busy}
          onClick={() => act(() => postJson(`/approvals/${ask.approval_id}/approve`, { target_hash: ask.target_hash }))}
        >
          변경 승인
        </Button>
      </Decide>
    </>
  );

  if (!data.spec) {
    return (
      <AgentLayout side={side}>
        <Before agent="A03" project={project} run={run} title={working ? "코드를 작성하고 있어요" : "기술 명세를 여기서 봅니다"} />
      </AgentLayout>
    );
  }

  // 바뀐 파일은 이름만 보여 준다. G3에 올라온 계획 밖 파일은 따로 표시한다.
  // 쓰려다 막힌 파일(refused)은 커밋에 없으므로 '바뀐 파일'에 섞지 않고 따로 보인다
  const refused = data.out_of_plan_kind === "refused";
  const touched = [...new Set([...(refused ? [] : extra), ...changed])].map((path) => [path, !refused && extra.includes(path) ? extraLabel : ""]);
  const skipped = refused ? data.out_of_plan.map((f) => [f.path, f.reason]) : [];
  return (
    <AgentLayout side={side}>
      <ArtHead title="기술 명세">
        {data.repository_url && (
          <a className={styles.linkButton} href={data.repository_url} target="_blank" rel="noreferrer">
            GitHub에서 코드 보기
            <Icon name="external" size={14} />
          </a>
        )}
      </ArtHead>
      <Spec spec={data.spec} touched={touched} skipped={skipped} />
    </AgentLayout>
  );
}

// 기술 명세: 구성 요소, API, 데이터, 바뀐 파일, 계획 밖이라 쓰지 않은 파일
function Spec({ spec, touched, skipped }) {
  const parts = [
    ["구성", (spec.components ?? []).map((c) => [c.name, c.role])],
    ["API", (spec.apis ?? []).map((a) => [`${a.method} ${a.path}`, a.purpose])],
    ["데이터", (spec.data_entities ?? []).map((e) => [e.name, (e.fields ?? []).map((f) => f.name).join(", ")])],
    ["바뀐 파일", touched],
    ["계획 밖이라 쓰지 않은 파일", skipped],
  ].filter(([, rows]) => rows.length);
  return (
    <Sheet className={styles.spec}>
      {typeof spec.architecture === "string" && <p>{spec.architecture}</p>}
      {parts.map(([title, rows]) => (
        <section key={title}>
          <h2>{title}</h2>
          <dl>
            {rows.map(([name, text], i) => (
              <div key={i}>
                <dt>{name}</dt>
                <dd>{text}</dd>
              </div>
            ))}
          </dl>
        </section>
      ))}
    </Sheet>
  );
}
