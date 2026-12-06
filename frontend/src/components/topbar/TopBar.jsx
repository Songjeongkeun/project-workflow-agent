import { Link, NavLink, useMatch } from "react-router-dom";
import { rolesText } from "../../utils/labels";
import Icon from "../icon/Icon";
import styles from "./TopBar.module.css";

// 맨 위 줄. 왼쪽 = 보고 있는 프로젝트와 그 메뉴, 오른쪽 = 어느 화면에서나 같은 내 메뉴
export default function TopBar({ me, pending, project, onLogout }) {
  const base = project ? `/projects/${project.id}` : "";
  const onStage = useMatch("/projects/:pid/agents/:agent");
  return (
    <header className={styles.top}>
      <Link to="/projects" className={styles.brand}>
        <Icon name="orbit" size={25} />
        Orbit
      </Link>
      {project ? (
        <nav className={styles.project} aria-label="프로젝트">
          <Link to={base} className={styles.name} aria-current={onStage ? "page" : undefined}>
            {project.name}
          </Link>
          <NavLink to={`${base}/runs`}>실행 기록</NavLink>
          <NavLink to={`${base}/changes`}>변경 요청</NavLink>
          <NavLink to={`${base}/members`}>멤버</NavLink>
        </nav>
      ) : (
        <nav className={styles.project} aria-label="프로젝트">
          <NavLink to="/projects" className={styles.name}>
            프로젝트
          </NavLink>
        </nav>
      )}
      <nav className={styles.mine} aria-label="내 메뉴">
        <NavLink to="/approvals" className={pending > 0 ? styles.waiting : ""}>
          결재 대기{pending > 0 && <b>{pending}</b>}
        </NavLink>
        <details className={styles.user}>
          <summary>
            <Icon name="user" />
            {me.name}
          </summary>
          <div className={styles.menu}>
            <p>{project ? `맡은 역할: ${rolesText(project.roles)}` : me.login_id}</p>
            <button onClick={onLogout}>로그아웃</button>
          </div>
        </details>
      </nav>
    </header>
  );
}
