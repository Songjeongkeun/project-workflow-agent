import { useRef, useState } from "react";
import { useNavigate, useOutletContext } from "react-router-dom";
import { getBlob, postForm, postJson } from "../../api/client";
import useApi, { POLL_MS } from "../../hooks/useApi";
import { AgentLayout, ArtHead, Composer, Criteria, Decide, Log, Before, Sheet, useAction } from "../../components/agent/Agent";
import Button from "../../components/button/Button";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Icon from "../../components/icon/Icon";
import Loading from "../../components/loading/Loading";
import formUrl from "./requirements-form.txt?url";
import styles from "./AgentPages.module.css";

const listText = (v) => (Array.isArray(v) ? v.join(", ") : v);

// A01 기획: 첫 입력은 txt 파일, 초안이 나온 뒤에는 대화로 고친다
export default function PlanPage() {
  const { project, reloadProject, run, reloadRun } = useOutletContext();
  const navigate = useNavigate();
  const path = `/projects/${project.id}/messages`;
  const planPath = `/projects/${project.id}/planning`;
  const [, error, data, reload] = useApi(path, POLL_MS);
  const version = data?.summary.planning_version ?? null;
  const [, , plan, reloadPlan] = useApi(version ? planPath : null, POLL_MS);
  const refresh = () => Promise.all([reload(), reloadPlan(), reloadProject(), reloadRun()]);
  const [busy, actionError, act] = useAction(refresh);
  const [freeTalk, setFreeTalk] = useState(null); // 답하지 않고 다른 말을 하기로 한 질문 id
  const fileInput = useRef(null);
  const [drag, setDrag] = useState(false); // 파일을 끌어 올려놓는 중

  if (!data) return <div className={styles.message}>{error ? <ErrorBox error={error} /> : <Loading />}</div>;

  const disabled = busy || data.processing;
  // 남은 질문을 필수부터 하나씩 묻는다. 입력한 말은 그 질문의 답이 된다
  const question = data.questions
    .filter((q) => q.status === "open")
    .sort((a, b) => Number(b.required) - Number(a.required))[0];
  const answering = question && question.id !== freeTalk;

  const handleSend = (body) =>
    act(() => postJson(path, answering ? { kind: "answer", body, answers: [{ question_id: question.id }] } : { kind: "revision", body }));

  const upload = (file) => {
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    form.append("kind", "description");
    act(() => postForm(`${path}/file`, form));
  };
  const handleFile = (e) => {
    const file = e.target.files?.[0];
    e.target.value = ""; // 같은 파일을 다시 골라도 동작하게
    upload(file);
  };
  const handleDrop = (e) => {
    e.preventDefault();
    setDrag(false);
    if (!disabled) upload(e.dataTransfer.files?.[0]);
  };

  const handleConfirm = async () => {
    const ok = await act(() => postJson(`${planPath}/confirm`, { version: plan.version, hash: plan.hash }));
    if (ok) navigate(`/projects/${project.id}`); // 다음 단계로
  };

  const openPdf = () =>
    act(async () => {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(await getBlob(`${planPath}/pdf`));
      a.download = `${project.name} 기획서.pdf`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    });

  const changed = plan?.changed ?? [];
  const hitTexts = plan ? plan.acceptance_criteria.filter((c) => changed.includes(c.id)).map((c) => c.condition) : [];

  const side = (
    <>
      <Log
        messages={data.messages}
        refs={hitTexts}
        empty="어떤 서비스를 만들고 싶으세요? 요구사항 명세서를 올려 주시면 기획서 초안으로 정리할게요."
        working={data.processing && "기획서를 정리하고 있습니다"}
      />
      <ErrorBox error={actionError || (!data.processing && data.error)} />
      {data.locked && (
        <p className={styles.help}>
          확정한 기획서입니다. 바꿀 내용은 기획 담당이 변경 요청으로 등록합니다.
          <Button block variant="secondary" to={`/projects/${project.id}/changes`}>
            변경 요청
          </Button>
        </p>
      )}
      {!data.locked && version && (
        <>
          {question && !data.processing && (
            <div className={styles.question}>
              <p>{answering ? question.body : "기획서에서 고칠 내용을 말합니다."}</p>
              <button type="button" onClick={() => setFreeTalk(answering ? question.id : null)}>
                {answering ? "다른 내용 말하기" : "질문에 답하기"}
              </button>
            </div>
          )}
          <Composer
            placeholder={data.processing ? "정리가 끝나면 입력할 수 있습니다" : answering ? "위 질문의 답을 입력하세요" : "고칠 내용을 입력하세요"}
            disabled={disabled}
            onSend={handleSend}
          />
        </>
      )}
      <Decide agent="A01" project={project} run={run} reload={refresh} note={run.ask?.kind === "G1" && run.ask.blocked}>
        <Button block className={styles.main} disabled={disabled || !plan?.can_confirm} onClick={handleConfirm}>
          기획서 확정
        </Button>
      </Decide>
    </>
  );

  const facts = plan && [
    ["사용자", listText(plan.target_users)],
    ["제공 환경", listText(plan.platforms)],
    ["기술", plan.tech_stack.map((t) => t.choice).filter(Boolean).join(", ")],
  ].filter(([, v]) => v);

  return (
    <AgentLayout side={side}>
      {!plan && !data.processing && !data.locked ? (
        <div className={styles.intake}>
          <h1>요구사항 명세서</h1>
          <p>만들 서비스의 요구사항을 올리면 기획서 초안으로 정리합니다.</p>
          <div
            className={`${styles.drop} ${drag ? styles.drag : ""}`}
            onDragOver={(e) => {
              e.preventDefault();
              setDrag(true);
            }}
            onDragLeave={() => setDrag(false)}
            onDrop={handleDrop}
          >
            <input ref={fileInput} type="file" accept=".txt,text/plain" hidden onChange={handleFile} />
            <Button disabled={disabled} onClick={() => fileInput.current.click()}>
              <Icon name="upload" size={17} />
              명세서 선택
            </Button>
            <span>또는 파일을 여기로 끌어오세요.</span>
          </div>
          <div className={styles.foot}>
            <span>TXT 파일 한 개 · 최대 500KB</span>
            <a href={formUrl} download="요구사항_명세서_양식.txt">
              <Icon name="download" size={15} />빈 양식 받기
            </a>
          </div>
        </div>
      ) : !plan ? (
        <Before
          agent="A01"
          project={project}
          run={run}
          working={data.processing}
          title={data.processing ? "기획서 초안을 작성하고 있어요" : "확정한 기획서를 여기서 봅니다"}
          text={data.processing && "명세서가 길면 몇 분 걸릴 수 있습니다."}
        />
      ) : (
        <>
          <ArtHead title="기획서" sub={`${plan.status === "confirmed" ? "확정" : "초안"} v${plan.version}`}>
            {plan.notion_url && (
              <a className={styles.linkButton} href={plan.notion_url} target="_blank" rel="noreferrer">
                Notion에서 열기
              </a>
            )}
            {plan.has_pdf && (
              <Button variant="secondary" disabled={busy} onClick={openPdf}>
                PDF 받기
              </Button>
            )}
          </ArtHead>
          <Sheet>
            <div className={styles.intro}>
              <h2>{project.name}</h2>
              {plan.summary && <p>{plan.summary}</p>}
              <dl>
                {facts.map(([k, v]) => (
                  <div key={k}>
                    <dt>{k}</dt>
                    <dd>{v}</dd>
                  </div>
                ))}
              </dl>
            </div>
            <Criteria
              hits={changed}
              features={plan.features.map((f) => ({
                ...f,
                note: f.included === false && "이번 출시에서 제외",
                criteria: plan.acceptance_criteria.filter((c) => c.feature_id === f.id),
              }))}
            />
          </Sheet>
        </>
      )}
    </AgentLayout>
  );
}
