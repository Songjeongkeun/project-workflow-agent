import { useEffect, useState } from "react";
import { useOutletContext } from "react-router-dom";
import { getJson, patchJson, postJson } from "../../api/client";
import useApi from "../../hooks/useApi";
import Button from "../../components/button/Button";
import ErrorBox from "../../components/errorbox/ErrorBox";
import Icon from "../../components/icon/Icon";
import Loading from "../../components/loading/Loading";
import Modal from "../../components/modal/Modal";
import PageTitle from "../../components/pagetitle/PageTitle";
import RolePicker from "../../components/rolepicker/RolePicker";
import TableCard from "../../components/tablecard/TableCard";
import { ROLE_LABEL, rolesText } from "../../utils/labels";
import styles from "./MembersPage.module.css";

const EMPTY = { login_id: "", slack_user_id: "", github_login: "", roles: [] };

// 멤버와 역할 (SCR-010)
// data = { members: [{ user_id, login_id, name, roles, slack_user_id, github_login, invited_by, is_owner }],
//          gates: [{ gate, role, owners }], gates_without_owner, can_edit, repository }
export default function MembersPage() {
  const { project, reloadProject } = useOutletContext();
  const [, error, data, reload] = useApi(`/projects/${project.id}/members`);
  // 열린 대화상자: { mode: "invite" } 또는 { mode: "edit", member }
  const [dialog, setDialog] = useState(null);
  const [inputs, setInputs] = useState(EMPTY);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  // GitHub 협력자 초대가 실패한 사람 (저장소에 초대하지 못했다는 안내)
  const [githubFailures, setGithubFailures] = useState([]);
  // 초대 창 아이디 칸 아래 찾은 사람 목록. picked = 목록에서 고른 아이디 (고른 뒤에는 다시 찾지 않는다)
  const [candidates, setCandidates] = useState([]);
  const [active, setActive] = useState(-1);
  const [picked, setPicked] = useState("");

  const inviting = dialog?.mode === "invite";
  const query = inputs.login_id.trim();

  // 아이디를 입력하고 잠깐 멈추면 사내 아이디와 이름으로 찾는다
  useEffect(() => {
    if (!inviting || !query || query === picked) {
      setCandidates([]);
      return;
    }
    let stale = false;
    const timer = setTimeout(async () => {
      try {
        const r = await getJson(`/projects/${project.id}/members/candidates?q=${encodeURIComponent(query)}`);
        if (!stale) {
          setCandidates(r.users);
          setActive(-1);
        }
      } catch {
        if (!stale) setCandidates([]);
      }
    }, 250);
    return () => {
      stale = true;
      clearTimeout(timer);
    };
  }, [inviting, query, picked, project.id]);

  if (!data) return <div className={styles.page}>{error ? <ErrorBox error={error} /> : <Loading />}</div>;

  const openInvite = () => {
    setInputs(EMPTY);
    setPicked("");
    setActionError("");
    setDialog({ mode: "invite" });
  };
  const openEdit = (member) => {
    setInputs({
      login_id: member.login_id,
      slack_user_id: member.slack_user_id ?? "",
      github_login: member.github_login ?? "",
      roles: member.roles,
    });
    setActionError("");
    setDialog({ mode: "edit", member });
  };
  const close = () => setDialog(null);

  // 찾은 사람을 고르면 아이디, Slack 사용자 ID, GitHub 아이디를 채운다
  const pick = (u) => {
    setInputs((p) => ({
      ...p,
      login_id: u.login_id,
      slack_user_id: u.slack_user_id ?? "",
      github_login: u.github_login ?? "",
    }));
    setPicked(u.login_id);
    setCandidates([]);
  };

  // 목록이 열려 있으면 위아래 화살표로 고르고 Enter로 채운다. Esc는 목록만 닫는다
  const handleIdKey = (e) => {
    if (!candidates.length) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      const step = e.key === "ArrowDown" ? 1 : -1;
      setActive((i) => (i + step + candidates.length) % candidates.length);
    } else if (e.key === "Enter" && active >= 0) {
      e.preventDefault();
      pick(candidates[active]);
    } else if (e.key === "Escape") {
      e.stopPropagation();
      setCandidates([]);
    }
  };

  // 초대 또는 역할 수정 저장
  const handleSubmit = async (e) => {
    e.preventDefault();
    setBusy(true);
    setActionError("");
    try {
      let result;
      if (dialog.mode === "invite") {
        result = await postJson(`/projects/${project.id}/members`, {
          login_id: inputs.login_id.trim(),
          roles: inputs.roles,
          slack_user_id: inputs.slack_user_id.trim() || null,
          github_login: inputs.github_login.trim() || null,
        });
      } else {
        result = await patchJson(`/projects/${project.id}/members/${dialog.member.user_id}`, {
          roles: inputs.roles,
          slack_user_id: inputs.slack_user_id.trim(),
          github_login: inputs.github_login.trim(),
        });
      }
      setGithubFailures(result?.github_failures ?? []);
      close();
      await reload();
      await reloadProject(); // 내 역할이 바뀌었을 수 있다 (왼쪽 메뉴, 위쪽 줄)
    } catch (e) {
      setActionError(e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={styles.page}>
      <PageTitle
        title="멤버와 역할"
        sub={`멤버 ${data.members.length}명 · 프로젝트 생성자가 멤버와 역할을 관리해요.`}
        actions={
          data.can_edit && (
            <Button onClick={openInvite}>
              <Icon name="userPlus" />
              멤버 초대
            </Button>
          )
        }
      />

      <TableCard>
        <table className={styles.table}>
          <thead>
            <tr>
              <th>이름</th>
              <th>역할</th>
              <th>Slack 사용자 ID</th>
              <th>GitHub 아이디</th>
              <th>초대한 사람</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {data.members.map((m) => (
              <tr key={m.user_id}>
                <td className={styles.strong}>
                  {m.name}
                  {m.is_owner && <i className={styles.creator}>생성자</i>}
                  <span className={styles.login}>{m.login_id}</span>
                </td>
                <td>{m.roles.length ? rolesText(m.roles) : "역할 없음"}</td>
                <td>{m.slack_user_id || "미등록"}</td>
                <td>{m.github_login || "미등록"}</td>
                <td>{m.invited_by ?? "-"}</td>
                <td>
                  {data.can_edit ? (
                    <button type="button" className={styles.linkButton} onClick={() => openEdit(m)}>
                      역할 수정
                    </button>
                  ) : (
                    "보기 전용"
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </TableCard>

      {data.repository && (
        <p className={styles.note}>
          GitHub 저장소 {data.repository} · GitHub 아이디가 있는 멤버는 협력자로 초대되고, 초대 메일(GitHub)과 Slack 메시지를 받습니다.
        </p>
      )}
      {githubFailures.length > 0 && (
        <section className={styles.warnBox}>
          <p className={styles.warnTitle}>GitHub 협력자로 초대하지 못했습니다</p>
          {githubFailures.map((f) => (
            <p key={f} className={styles.warnText}>{f}</p>
          ))}
          <p className={styles.warnText}>GitHub 아이디를 확인해 [역할 수정]에서 고치면 다시 초대합니다.</p>
        </section>
      )}

      <section className={styles.panel}>
        <h2 className={styles.panelTitle}>승인 담당</h2>
        <ol className={styles.gates}>
          {data.gates.map((g) => (
            <li key={g.gate}>
              <p className={styles.gateName}>
                <small>{g.gate}</small>
                {ROLE_LABEL[g.role]}
              </p>
              <p className={g.owners.length ? styles.owners : styles.noOwner}>{g.owners.join(" · ") || "미지정"}</p>
            </li>
          ))}
        </ol>
      </section>

      <p className={styles.note}>담당 역할을 가진 멤버 한 명이 승인하면 다음 단계로 진행합니다.</p>

      {data.gates_without_owner.length > 0 && (() => {
        // "G4 배포" 처럼 지점과 담당 역할. 여러 개면 한 상자에 모은다
        const names = data.gates_without_owner.map((gate) => {
          const g = data.gates.find((x) => x.gate === gate);
          return `${gate} ${ROLE_LABEL[g?.role] ?? ""}`;
        });
        const roles = names.map((n) => n.split(" ")[1]).join(", ");
        return (
          <section className={styles.warnBox}>
            <p className={styles.warnTitle}>{names.join(" · ")} 담당자가 없습니다</p>
            <p className={styles.warnText}>
              {data.can_edit
                ? `승인을 요청하려면 [역할 수정]에서 ${roles} 담당을 지정하세요.`
                : `프로젝트 생성자에게 ${roles} 담당 지정을 요청하세요.`}
            </p>
          </section>
        );
      })()}

      {dialog && (
        <Modal title={inviting ? "멤버 초대" : "역할 수정"} onClose={close}>
          <p className={styles.dialogSub}>
            {inviting
              ? "프로젝트에 참여할 팀원과 역할을 지정합니다."
              : `${dialog.member.name}의 역할, Slack 사용자 ID, GitHub 아이디를 바꿉니다.`}
          </p>
          <form className={styles.form} onSubmit={handleSubmit}>
            <div className={styles.field}>
              <label htmlFor="member-login-id">아이디</label>
              <div className={styles.idBox}>
                <input
                  id="member-login-id"
                  value={inputs.login_id}
                  onChange={(e) => setInputs((p) => ({ ...p, login_id: e.target.value }))}
                  onKeyDown={inviting ? handleIdKey : undefined}
                  onBlur={() => setTimeout(() => setCandidates([]), 150)}
                  placeholder={inviting ? "사내 아이디나 이름으로 찾기" : "팀원의 사내 아이디"}
                  readOnly={!inviting}
                  className={!inviting ? styles.readOnly : ""}
                  autoFocus={inviting}
                  autoComplete="off"
                  role={inviting ? "combobox" : undefined}
                  aria-expanded={inviting ? candidates.length > 0 : undefined}
                  aria-controls={inviting ? "member-candidates" : undefined}
                />
                {inviting && candidates.length > 0 && (
                  <ul id="member-candidates" className={styles.suggest} role="listbox">
                    {candidates.map((u, i) => (
                      <li key={u.user_id} role="option" aria-selected={i === active}>
                        <button
                          type="button"
                          className={i === active ? styles.suggestActive : ""}
                          onMouseDown={(e) => e.preventDefault()}
                          onClick={() => pick(u)}
                        >
                          <span className={styles.suggestName}>
                            {u.name}
                            <span className={styles.login}>{u.login_id}</span>
                          </span>
                          <span className={styles.suggestIds}>
                            Slack {u.slack_user_id || "미등록"} · GitHub {u.github_login || "미등록"}
                          </span>
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
              {inviting && picked && picked === query && (
                <span className={styles.hint}>
                  등록된 Slack 사용자 ID와 GitHub 아이디를 채웠습니다. 고치면 이 팀원의 다른 프로젝트에도 같이 바뀝니다.
                </span>
              )}
            </div>
            <div className={styles.field}>
              역할 · 여러 개 선택 가능
              <RolePicker value={inputs.roles} onChange={(roles) => setInputs((p) => ({ ...p, roles }))} />
            </div>
            <label className={styles.field}>
              Slack 사용자 ID
              <input
                value={inputs.slack_user_id}
                onChange={(e) => setInputs((p) => ({ ...p, slack_user_id: e.target.value }))}
                placeholder="U로 시작하는 사용자 ID"
              />
              <span className={styles.hint}>승인 요청 알림을 받을 계정입니다.</span>
            </label>
            <label className={styles.field}>
              GitHub 아이디
              <input
                value={inputs.github_login}
                onChange={(e) => setInputs((p) => ({ ...p, github_login: e.target.value }))}
                placeholder="예: octocat"
              />
              <span className={styles.hint}>
                {data.repository
                  ? `${data.repository} 저장소에 협력자로 초대합니다. GitHub 메일과 Slack으로 초대 안내가 갑니다.`
                  : "프로젝트 저장소가 생기면 협력자 초대에 씁니다."}
              </span>
            </label>
            {inviting && <p className={styles.hint}>이미 있는 계정만 초대할 수 있습니다. 계정은 운영 담당자가 서버에서 만듭니다.</p>}
            <ErrorBox error={actionError} />
            <div className={styles.buttons}>
              <Button type="button" variant="secondary" onClick={close}>
                취소
              </Button>
              <Button disabled={busy || (inviting && !inputs.login_id.trim())}>{inviting ? "초대" : "저장"}</Button>
            </div>
          </form>
        </Modal>
      )}
    </div>
  );
}
