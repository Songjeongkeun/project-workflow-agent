import { Fragment, useEffect, useRef, useState } from "react";
import { useOutletContext } from "react-router-dom";
import { postJson, postForm } from "../../api/client";
import useApi, { POLL_MS } from "../../hooks/useApi";
import Button from "../../components/button/Button";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Loading from "../../components/loading/Loading";
import PageTitle from "../../components/pagetitle/PageTitle";
import StatusBadge from "../../components/statusbadge/StatusBadge";
import formUrl from "./requirements-form.txt?url";
import styles from "./ChatPage.module.css";

// 대화 (SCR-003)
// data = { messages: [{ id, sender, kind, body, created_at, author }], questions: [{ id, body, status, required }],
//          summary: { features, feature_items: [{id, name}], open_questions, unknown_count, planning_version },
//          processing, locked, error }
export default function ChatPage() {
  const { project, reloadProject } = useOutletContext();
  const path = `/projects/${project.id}/messages`;
  const [, error, data, reload] = useApi(path, POLL_MS);
  const [text, setText] = useState("");
  const [replyId, setReplyId] = useState(null); // 답하는 중인 질문 id
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  const log = useRef(null);
  const composer = useRef(null);
  const fileInput = useRef(null); // 훅은 아래 조기 return보다 위에 둔다 (렌더마다 개수가 같아야 한다)

  // 새 메시지가 오면 대화 기록 상자를 맨 아래로
  useEffect(() => {
    if (log.current) log.current.scrollTop = log.current.scrollHeight;
  }, [data?.messages.length, data?.processing]);

  if (!data) return <div className={styles.page}>{error ? <ErrorBox error={error} /> : <Loading />}</div>;

  const s = data.summary;
  const hasDraft = s.planning_version !== null;
  const disabled = data.locked || data.processing || busy;
  // 필수 질문을 먼저 하나씩 보여 준다 (피그마 "확인할 내용")
  const open = data.questions.filter((q) => q.status === "open").sort((a, b) => Number(b.required) - Number(a.required));
  const question = open[0];
  const reply = open.find((q) => q.id === replyId); // 지금 답하는 질문

  // 메시지를 보내고 대화와 프로젝트 상태를 다시 불러온다
  const sendMessage = async (send) => {
    setBusy(true);
    setActionError("");
    try {
      await send();
      await reload();
      await reloadProject();
      return true;
    } catch (e) {
      setActionError(e.message);
      return false;
    } finally {
      setBusy(false);
    }
  };

  // 질문에 답하는 중이면 답변으로, 아니면 수정 요청으로 보낸다
  const handleSubmit = async (e) => {
    e?.preventDefault();
    if (text.trim().length === 0 || disabled) return;
    const message = reply
      ? { kind: "answer", body: text, answers: [{ question_id: reply.id }] }
      : { kind: "revision", body: text };
    const ok = await sendMessage(() => postJson(path, message));
    if (ok) {
      setText("");
      setReplyId(null);
    }
  };

  // 첫 입력: txt 파일을 고르면 바로 보내고 기획서 초안을 만든다
  const handleFile = async (e) => {
    const file = e.target.files?.[0];
    e.target.value = ""; // 같은 파일을 다시 골라도 동작하게
    if (!file || disabled) return;
    const form = new FormData();
    form.append("file", file);
    form.append("kind", "description");
    await sendMessage(() => postForm(`${path}/file`, form));
  };

  // Enter는 보내기, Shift + Enter는 줄바꿈
  const handleKeyDown = (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      handleSubmit();
    }
  };

  // 질문을 고르면 입력창이 그 질문의 답변 칸이 된다
  const handleReply = () => {
    setReplyId(question.id);
    composer.current?.focus();
  };

  const badge = data.processing ? <span className={styles.processing}>처리 중</span> : <StatusBadge status={project.status} />;

  // 확정 뒤 안내 (피그마 "확정 뒤 안내"): 대화 입력 대신 변경 요청으로 안내
  if (data.locked) {
    return (
      <div className={styles.page}>
        <PageTitle title="대화" sub={summaryText(s)} />
        <section className={styles.lockedBox}>
          <p className={styles.lockedTitle}>기획서가 확정된 뒤 보낸 내용은 변경 요청으로 등록됩니다.</p>
          <p className={styles.help}>기존 승인 버전은 직접 수정하지 않습니다. 변경 범위와 다시 승인할 지점을 먼저 확인합니다.</p>
        </section>
        <div>
          <Button variant="secondary" to={`/projects/${project.id}/changes`} className={styles.wideButton}>
            변경 요청 보기
          </Button>
        </div>
        <MessageLog messages={data.messages} />
      </div>
    );
  }

  return (
    <div className={styles.page}>
      <PageTitle
        title="대화"
        sub={data.processing ? "에이전트가 요구사항을 정리하고 있습니다." : summaryText(s)}
        actions={badge}
      />

      {/* 추출 실패 (피그마 "추출 실패") */}
      {data.error && !data.processing && (
        <section className={styles.failBox}>
          <p className={styles.failTitle}>요구사항 정리에 실패했습니다</p>
          <p className={styles.help}>
            실패한 항목: {data.error}
            <br />
            기존 대화와 정리된 기능은 유지됩니다.
          </p>
          <Button
            variant="secondary"
            onClick={() => (hasDraft ? composer.current?.focus() : fileInput.current?.click())}
            className={styles.wideButton}
          >
            {hasDraft ? "다시 입력하기" : "파일 다시 올리기"}
          </Button>
        </section>
      )}

      <div className={styles.layout}>
        <div className={styles.left}>
          <section className={styles.log} ref={log}>
            {data.messages.length === 0 && (
              <p className={styles.help}>아직 대화가 없습니다. 아래에서 요구사항 명세서를 올리면 기획서 초안이 만들어집니다.</p>
            )}
            {data.messages.map((m, i) => (
              <Fragment key={m.id}>
                {m.sender === "agent" && i > 0 && <hr className={styles.divider} />}
                <div className={styles.message}>
                  <p className={m.sender === "agent" ? styles.agentName : styles.userName}>
                    {m.sender === "agent" ? "Orbit" : m.author ?? "나"}
                  </p>
                  <p className={styles.body}>{m.body}</p>
                </div>
              </Fragment>
            ))}
            {data.processing && (
              <>
                {data.messages.length > 0 && <hr className={styles.divider} />}
                <div className={styles.message}>
                  <p className={styles.agentName}>Orbit</p>
                  <p className={`${styles.body} ${styles.muted}`}>요구사항을 정리하고 있습니다…</p>
                </div>
              </>
            )}
            {hasDraft && !data.processing && (
              <Button variant="secondary" to={`/projects/${project.id}/planning`} className={styles.draftButton}>
                기획서 초안 보기
              </Button>
            )}
            {question && !data.processing && (
              <>
                <hr className={styles.divider} />
                <div className={styles.message}>
                  <p className={styles.agentName}>Orbit · {question.required ? "필수" : "선택"} 질문</p>
                  <p className={styles.body}>{question.body}</p>
                  <Button variant="secondary" disabled={disabled} onClick={handleReply} className={styles.draftButton}>
                    이 질문에 답하기
                  </Button>
                </div>
              </>
            )}
          </section>

          <input ref={fileInput} type="file" accept=".txt,text/plain" hidden onChange={handleFile} />
          {hasDraft ? (
            <form className={styles.composer} onSubmit={handleSubmit}>
              {reply && (
                <p className={styles.replying}>
                  답하는 질문: {reply.body}
                  <button type="button" onClick={() => setReplyId(null)}>취소</button>
                </p>
              )}
              <textarea
                ref={composer}
                rows={2}
                placeholder={
                  data.processing
                    ? "정리가 끝날 때까지 기다려 주세요"
                    : reply
                      ? "답변을 입력하세요"
                      : "추가하거나 변경할 내용을 입력하세요"
                }
                value={text}
                onChange={(e) => setText(e.target.value)}
                onKeyDown={handleKeyDown}
                disabled={disabled}
              />
              <div className={styles.composerBottom}>
                <span className={styles.small}>Shift + Enter로 줄바꿈</span>
                <Button disabled={disabled || !text.trim()} className={styles.sendButton}>
                  보내기
                </Button>
              </div>
            </form>
          ) : (
            <section className={styles.upload}>
              <p className={styles.uploadTitle}>요구사항 명세서를 올려 주세요</p>
              <p className={styles.help}>txt 파일만 올릴 수 있습니다 (500KB까지). 파일을 고르면 바로 기획서 초안을 만듭니다.</p>
              <div className={styles.uploadButtons}>
                <Button disabled={disabled} onClick={() => fileInput.current?.click()}>
                  {data.processing ? "초안 만드는 중" : "txt 파일 선택"}
                </Button>
                <a href={formUrl} download="요구사항_명세서_양식.txt">빈 양식 받기</a>
              </div>
            </section>
          )}
          <ErrorBox error={actionError} />
        </div>

        <aside className={styles.side}>
          <section className={styles.panel}>
            <h2 className={styles.panelTitle}>정리한 기능</h2>
            {s.feature_items?.length ? (
              <ul className={styles.features}>
                {s.feature_items.map((f) => (
                  <li key={f.id ?? f.name}>
                    {f.id && <span className={styles.featureId}>{f.id}</span>}
                    {f.name}
                  </li>
                ))}
              </ul>
            ) : (
              <p className={styles.help}>정리가 끝나면 표시됩니다.</p>
            )}
          </section>
        </aside>
      </div>
    </div>
  );
}

// "기능 5개 · 남은 질문 1개 · 미정 항목 1개"
function summaryText(s) {
  return `기능 ${s.features.length}개  ·  남은 질문 ${s.open_questions}개  ·  미정 항목 ${s.unknown_count}개`;
}

// 확정 뒤 화면 아래에 지난 대화를 읽기 전용으로 보여 준다
function MessageLog({ messages }) {
  if (messages.length === 0) return null;
  return (
    <section className={styles.log}>
      {messages.map((m, i) => (
        <Fragment key={m.id}>
          {m.sender === "agent" && i > 0 && <hr className={styles.divider} />}
          <div className={styles.message}>
            <p className={m.sender === "agent" ? styles.agentName : styles.userName}>
              {m.sender === "agent" ? "Orbit" : m.author ?? "나"}
            </p>
            <p className={styles.body}>{m.body}</p>
          </div>
        </Fragment>
      ))}
    </section>
  );
}
