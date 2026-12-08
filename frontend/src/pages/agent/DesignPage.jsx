import { useState, useRef } from "react";
import { useNavigate, useOutletContext } from "react-router-dom";
import { postJson, postForm } from "../../api/client";
import useApi, { POLL_MS } from "../../hooks/useApi";
import { AgentLayout, ArtHead, Before, Composer, Decide, Log, Nothing, Sheet, useAction } from "../../components/agent/Agent";
import Button from "../../components/button/Button";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Icon from "../../components/icon/Icon";
import Loading from "../../components/loading/Loading";
import styles from "./AgentPages.module.css";

// 화면 그림. 그림을 받아 두지 않았으면 Figma 미리보기 (Figma에 로그인한 사람에게 보인다)
function Shot({ screen, image }) {
  if (image) return <img src={image} alt={`${screen.name} 화면`} />;
  if (!/figma\.com\/(design|file)\//.test(screen.figma_url ?? "")) return <Nothing>아직 그림이 없습니다.</Nothing>;
  const url = new URL(screen.figma_url);
  url.hostname = "embed.figma.com";
  url.searchParams.set("embed-host", "orbit");
  return <iframe title={`${screen.name} 화면`} src={url.href} allowFullScreen />;
}

// A02 화면 설계: 그릴 화면을 확인하고, 그린 화면을 보며 대화로 고치고, 승인한다
export default function DesignPage() {
  const { project, reloadProject, run, reloadRun } = useOutletContext();
  const navigate = useNavigate();
  const [, error, data, reload] = useApi(`/projects/${project.id}/agents/A02`, POLL_MS);
  // 화면 그림: 페이지를 열 때마다 받는다. 서버는 Figma 파일이 고쳐졌을 때만 새 그림을 받아 온다
  const [, , shots, reloadShots] = useApi(data?.version ? `/projects/${project.id}/screen-images?v=${data.version}` : null);
  const [reloading, setReloading] = useState(false);
  const reloadFigma = async () => {
    setReloading(true);
    try {
      await reloadShots();
    } finally {
      setReloading(false);
    }
  };
  const refresh = () => Promise.all([reload(), reloadProject(), reloadRun()]);
  const [busy, actionError, act] = useAction(refresh);
  const [picked, setPicked] = useState(null);
  const cssInput = useRef(null); // 훅은 아래의 이른 return보다 먼저 부른다

  if (!data) return <div className={styles.message}>{error ? <ErrorBox error={error} /> : <Loading />}</div>;

  const { ask } = run;
  const working = run.status === "running" && run.current_step === "A02";
  const changed = data.screens.filter((s) => s.changed);
  const screen = data.screens.find((s) => s.id === picked) ?? changed[0] ?? data.screens[0];
  const images = shots?.images ?? {};
  const criteria = screen ? data.features.filter((f) => screen.features.includes(f.id)).flatMap((f) => f.criteria) : [];

  const handleCss = (e) => {
    const file = e.target.files?.[0]
    e.target.value = ""
    if (!file) return
    const form = new FormData()
    form.append("file", file)                
    act(() => postForm(`/runs/${run.run_id}/style`, form))
  }
  const decide = (decision, comment) => act(() => postJson(`/approvals/${ask.approval_id}/${decision}`, { target_hash: ask.target_hash, comment }));
  const handleApprove = async () => {
    if (await decide("approve")) navigate(`/projects/${project.id}`);
  };

  const side = (
    <>
      <Log
        messages={data.messages}
        refs={changed.map((s) => s.name)}
        empty="기획서를 확정하면 화면을 그리기 시작합니다."
        working={working && "Figma에 화면을 그리고 있습니다"}
      />
      <ErrorBox error={actionError} />
      {ask?.kind === "G2" && ask.can_decide && (
        <Composer label={screen && `${screen.name} 수정 요청`} placeholder="고칠 내용을 입력하세요" disabled={busy} onSend={(text) => decide("reject", screen ? `[${screen.name}] ${text}` : text)} />
      )}
      <Decide agent="A02" project={project} run={run} reload={refresh}>
        {ask?.kind === "scope" ? (
          <Button block className={styles.main} disabled={busy} onClick={() => act(() => postJson(`/runs/${run.run_id}/scope-confirm`))}>
            이대로 그리기
          </Button>
        ) : (
          <Button block className={styles.main} disabled={busy} onClick={handleApprove}>
            화면 승인
          </Button>
        )}
      </Decide>
    </>
  );

  if (data.scope) {
    return (
      <AgentLayout side={side}>
        <ArtHead title="그릴 화면" sub={`${data.scope.frames.length}개`} />
        <Sheet className={styles.scope}>
          <ul>
            {data.scope.frames.map((f) => (
              <li key={f}>{f.replace(/^SCR-\d+ /, "")}</li>
            ))}
          </ul>
          <p>{data.scope.changes}</p>
          <p>디자인 기준: {data.scope.style ? `${data.scope.style.name} (${Math.ceil(data.scope.style.bytes / 1024)}KB)` : "없음 (자동으로 정합니다)"}</p>
          {ask?.kind === "scope" && ask.can_decide && (
            <>
            <input ref={cssInput} type="file" accept=".css,text/css" hidden onChange={handleCss} />
            <Button disabled={busy} onClick={() => cssInput.current.click()}>
              {data.scope.style ? "CSS 바꾸기" : "CSS 올리기"}
            </Button>
            </>
          )}
          {data.scope.figma_file.startsWith("http") && (
            <a href={data.scope.figma_file} target="_blank" rel="noreferrer">
              작업할 Figma 파일 열기
            </a>
          )}
        </Sheet>
      </AgentLayout>
    );
  }
  if (!screen) {
    const skipped = run.steps.find((s) => s.agent === "A02")?.status === "skipped";
    return (
      <AgentLayout side={side}>
        {skipped ? (
          <Nothing>화면이 없는 서비스라 이 단계를 건너뜁니다.</Nothing>
        ) : (
          <Before agent="A02" project={project} run={run} title={working ? "Figma에서 화면을 그리고 있어요" : "그린 화면을 여기서 봅니다"} />
        )}
      </AgentLayout>
    );
  }
  return (
    <AgentLayout side={side}>
      <ArtHead title="화면 설계안" sub={screen.changed ? `${screen.name} · 방금 수정` : screen.name}>
        {Object.keys(images).length > 0 && (
          <button type="button" className={styles.linkButton} disabled={reloading} onClick={reloadFigma}
            title="Figma에서 직접 고친 내용을 다시 받아 옵니다">
            {reloading ? "불러오는 중…" : "Figma에서 다시 불러오기"}
          </button>
        )}
        {screen.figma_url && (
          <a className={styles.linkButton} href={screen.figma_url} target="_blank" rel="noreferrer">
            Figma에서 열기
            <Icon name="external" size={14} />
          </a>
        )}
      </ArtHead>
      <div className={styles.screens}>
        <div className={styles.shot}>
          <Shot key={screen.id} screen={screen} image={images[screen.id]} />
        </div>
        <ul className={styles.thumbs} aria-label="볼 화면 고르기">
          {data.screens.map((s) => (
            <li key={s.id}>
              <button type="button" aria-pressed={s === screen} onClick={() => setPicked(s.id)}>
                {images[s.id] ? <img src={images[s.id]} alt="" loading="lazy" /> : <i />}
                <span className={s.changed ? styles.changed : ""}>{s.name}</span>
              </button>
            </li>
          ))}
        </ul>
        {criteria.length > 0 && (
          <div className={styles.why}>
            <h3>이 화면에 담은 완료 조건</h3>
            <ul>
              {criteria.map((c) => (
                <li key={c.id}>{c.condition}</li>
              ))}
            </ul>
          </div>
        )}
      </div>
    </AgentLayout>
  );
}
