import { Link, NavLink, useLocation } from "react-router-dom";
import { rolesText } from "../../utils/labels";
import styles from "./Sidebar.module.css";

// 프로젝트 안의 메뉴 (예전에는 위쪽 탭이었다)
const PROJECT_MENU = [
  { path: "", label: "실행 상태" },
  { path: "/chat", label: "대화" },
  { path: "/planning", label: "기획서" },
  { path: "/runs", label: "실행 기록" },
  { path: "/changes", label: "변경 요청" },
  { path: "/members", label: "멤버와 역할" },
];

// 왼쪽 메뉴 (어두운 색)
// 위: 프로젝트(진행 중 / 완료, 각 개수), 결재 대기(대기 건수)
// 가운데: 프로젝트 안이면 프로젝트 이름과 그 프로젝트의 메뉴
// 아래: 사용자 이름, 역할(프로젝트 안) 또는 아이디, 로그아웃
export default function Sidebar({ me, pending, counts, project, onLogout }) {
  const linkClass = ({ isActive }) => `${styles.link} ${isActive ? styles.active : ""}`;
  const base = project ? `/projects/${project.id}` : "";

  // 프로젝트 목록은 ?view=active|done 으로 나눈다 (NavLink는 ?뒤를 보지 않아 직접 비교)
  const location = useLocation();
  const onList = location.pathname === "/projects";
  const view = new URLSearchParams(location.search).get("view") === "done" ? "done" : "active";
  const listClass = (name) => `${styles.link} ${onList && view === name ? styles.active : ""}`;

  return (
    <aside className={styles.sidebar}>
      {/* 로고를 누르면 메인 화면(진행 중인 프로젝트)으로 */}
      <Link to="/projects?view=active" className={styles.brand}>
        Orbit
      </Link>
      <nav className={styles.nav}>
        <div className={styles.group}>
          <div className={styles.groupTitle}>프로젝트</div>
          <Link to="/projects?view=active" className={`${listClass("active")} ${styles.sub}`}>
            진행 중인 프로젝트 <span className={styles.count}>{counts?.active ?? 0}</span>
          </Link>
          <Link to="/projects?view=done" className={`${listClass("done")} ${styles.sub}`}>
            완료된 프로젝트 <span className={styles.count}>{counts?.done ?? 0}</span>
          </Link>
        </div>
        <NavLink to="/approvals" className={linkClass}>
          결재 대기 <span className={styles.count}>{pending ?? 0}</span>
        </NavLink>
      </nav>

      {project && (
        <div className={styles.project}>
          <div className={styles.projectName}>{project.name}</div>
          <nav className={styles.nav}>
            {PROJECT_MENU.map((item) => (
              <NavLink key={item.path} to={`${base}${item.path}`} end={item.path === ""} className={linkClass}>
                {item.label}
              </NavLink>
            ))}
          </nav>
        </div>
      )}

      <div className={styles.user}>
        <div className={styles.userName}>{me.name}</div>
        <div className={styles.userSub}>{project && project.roles.length ? rolesText(project.roles) : me.login_id}</div>
        <button className={styles.logout} onClick={onLogout}>
          로그아웃
        </button>
      </div>
    </aside>
  );
}
