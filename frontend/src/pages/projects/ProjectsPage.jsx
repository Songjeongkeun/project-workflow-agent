import { useContext, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { postJson } from "../../api/client";
import { AuthContext } from "../../context/AuthContext";
import useApi, { POLL_MS } from "../../hooks/useApi";
import Button from "../../components/button/Button";
import Empty from "../../components/empty/Empty";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Loading from "../../components/loading/Loading";
import Modal from "../../components/modal/Modal";
import PageTitle from "../../components/pagetitle/PageTitle";
import ProjectCard from "../../components/projectcard/ProjectCard";
import { ROLE_LABEL, ROLES } from "../../utils/labels";
import styles from "./ProjectsPage.module.css";

// 프로젝트 목록 (SCR-002). data = { projects: [...] }
export default function ProjectsPage() {
  const [loading, error, data] = useApi("/projects", POLL_MS);
  const { me, refresh } = useContext(AuthContext);
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const [creating, setCreating] = useState(false);
  const [name, setName] = useState("");
  // 같이 초대할 팀원: { login_id: [역할, ...] }. 키가 있으면 초대한다
  const [invites, setInvites] = useState({});
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  // 팀원 목록은 대화상자를 열 때만 불러온다
  const [, usersError, usersData] = useApi(creating ? "/users" : null);
  const teammates = (usersData?.users ?? []).filter((u) => u.login_id !== me?.login_id);

  const closeDialog = () => {
    setCreating(false);
    setName("");
    setInvites({});
    setActionError("");
  };

  const toggleMember = (loginId) =>
    setInvites((prev) => {
      const next = { ...prev };
      if (loginId in next) delete next[loginId];
      else next[loginId] = [];
      return next;
    });
  const toggleRole = (loginId, role) =>
    setInvites((prev) => {
      const roles = prev[loginId] ?? [];
      return { ...prev, [loginId]: roles.includes(role) ? roles.filter((r) => r !== role) : [...roles, role] };
    });

  // 새 프로젝트를 만들면 (고른 팀원도 함께 초대하고) 대화 화면으로
  const handleSubmit = async (e) => {
    e.preventDefault();
    if (name.trim().length === 0) return;
    setBusy(true);
    setActionError("");
    try {
      const members = Object.entries(invites).map(([login_id, roles]) => ({ login_id, roles }));
      const result = await postJson("/projects", { name: name.trim(), members });
      await refresh();
      navigate(`/projects/${result.id}/chat`);
    } catch (e) {
      setActionError(e.message);
    } finally {
      setBusy(false);
    }
  };

  const newButton = <Button onClick={() => setCreating(true)}>새 프로젝트</Button>;
  const empty = data && data.projects.length === 0;
  // 왼쪽 메뉴에서 고른 종류 (?view=done 이면 완료, 아니면 진행 중)
  const isDone = searchParams.get("view") === "done";
  const shown = (data?.projects ?? []).filter((p) => (p.status === "done") === isDone);
  const viewEmpty = data && !empty && shown.length === 0;

  return (
    <div className={styles.page}>
      <PageTitle
        title={isDone ? "완료된 프로젝트" : "진행 중인 프로젝트"}
        sub="내가 참여한 프로젝트"
        actions={!empty && newButton}
      />
      <ErrorBox error={error} />
      {loading && !data && <Loading />}
      {empty && <Empty title="아직 참여한 프로젝트가 없습니다" description="새 프로젝트를 만들어 시작하세요." action={newButton} />}
      {viewEmpty && (
        <Empty
          title={isDone ? "완료된 프로젝트가 없습니다" : "진행 중인 프로젝트가 없습니다"}
          description={isDone ? "배포까지 끝난 프로젝트가 여기에 모입니다." : "새 프로젝트를 만들어 시작하세요."}
        />
      )}
      <div className={styles.list}>
        {shown.map((project) => (
          <ProjectCard key={project.id} project={project} />
        ))}
      </div>

      {creating && (
        <Modal title="새 프로젝트" onClose={closeDialog}>
          <form className={styles.form} onSubmit={handleSubmit}>
            <label className={styles.field}>
              프로젝트 이름
              <input
                placeholder="프로젝트 이름을 입력하세요"
                value={name}
                onChange={(e) => setName(e.target.value)}
                autoFocus
              />
            </label>
            <p className={styles.help}>생성 후 대화에서 만들 서비스를 설명합니다.</p>

            <div className={styles.inviteHead}>
              팀원 초대 <span>선택 · 나중에 [멤버와 역할]에서도 할 수 있습니다</span>
            </div>
            <p className={styles.me}>나({me?.name})는 기획 담당으로 들어갑니다.</p>
            <ErrorBox error={usersError} />
            <ul className={styles.invites}>
              {teammates.map((u) => {
                const picked = u.login_id in invites;
                return (
                  <li key={u.login_id} className={`${styles.invite} ${picked ? styles.picked : ""}`}>
                    <label className={styles.person}>
                      <input type="checkbox" checked={picked} onChange={() => toggleMember(u.login_id)} />
                      <span className={styles.personName}>{u.name}</span>
                      <span className={styles.personId}>{u.login_id}</span>
                    </label>
                    {picked && (
                      <div className={styles.chips}>
                        {ROLES.map((role) => (
                          <button
                            key={role}
                            type="button"
                            className={`${styles.chip} ${invites[u.login_id].includes(role) ? styles.chipOn : ""}`}
                            onClick={() => toggleRole(u.login_id, role)}
                          >
                            {ROLE_LABEL[role]}
                          </button>
                        ))}
                      </div>
                    )}
                  </li>
                );
              })}
              {usersData && teammates.length === 0 && <li className={styles.me}>초대할 다른 계정이 없습니다.</li>}
            </ul>

            <ErrorBox error={actionError} />
            <div className={styles.buttons}>
              <Button type="button" variant="secondary" onClick={closeDialog}>
                취소
              </Button>
              <Button disabled={busy || !name.trim()}>{busy ? "만드는 중…" : "프로젝트 만들기"}</Button>
            </div>
          </form>
        </Modal>
      )}
    </div>
  );
}
