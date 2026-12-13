import { useContext, useEffect } from "react";
import { Navigate, Outlet, useLocation, useMatch, useNavigate } from "react-router-dom";
import { AuthContext } from "../../context/AuthContext";
import useApi, { POLL_MS } from "../../hooks/useApi";
import TopBar from "../../components/topbar/TopBar";
import Loading from "../../components/loading/Loading";
import styles from "./AppLayout.module.css";

const LAST_PROJECT = "orbit.project";

// 로그인한 화면의 공통 구성: 위쪽 줄 + 본문
// 프로젝트 안(/projects/:pid/...)이면 프로젝트를 여기서 한 번 불러와 위쪽 줄과 프로젝트 화면(ProjectLayout)이 같이 쓴다.
export default function AppLayout() {
  const { me, loading, logout } = useContext(AuthContext);
  const navigate = useNavigate();
  const location = useLocation();
  // 결재 대기 건수를 3초마다 갱신
  const [, , liveMe] = useApi(me ? "/me" : null, POLL_MS);

  const match = useMatch("/projects/:pid/*");
  // 결재 대기로 가도 위쪽 메뉴가 바뀌지 않게, 방금 보던 프로젝트를 그대로 둔다
  const onApprovals = useMatch("/approvals/*");
  const pid = match?.params.pid ?? (onApprovals ? sessionStorage.getItem(LAST_PROJECT) : null);
  const [, projectError, project, reloadProject] = useApi(me && pid ? `/projects/${pid}` : null, POLL_MS);
  useEffect(() => {
    if (project) sessionStorage.setItem(LAST_PROJECT, project.id);
  }, [project]);

  if (loading) {
    return (
      <div className={styles.center}>
        <Loading />
      </div>
    );
  }
  // 로그인한 뒤 보던 화면(예: Slack 알림 링크)으로 돌아오도록 주소를 넘긴다
  if (!me) return <Navigate to="/login" replace state={{ from: location.pathname + location.search }} />;

  const handleLogout = async () => {
    await logout();
    sessionStorage.removeItem(LAST_PROJECT);
    navigate("/login");
  };

  return (
    <div className={styles.shell}>
      <TopBar
        me={me}
        pending={liveMe?.pending_approvals ?? me.pending_approvals}
        project={pid ? project : null}
        onLogout={handleLogout}
      />
      <main className={styles.main}>
        <Outlet context={{ project, projectError, reloadProject }} />
      </main>
    </div>
  );
}
