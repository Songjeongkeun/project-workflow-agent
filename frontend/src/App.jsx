import { createBrowserRouter, Navigate, RouterProvider } from "react-router-dom";
import AppLayout from "./layouts/applayout/AppLayout";
import ProjectLayout from "./layouts/projectlayout/ProjectLayout";
import LoginPage from "./pages/login/LoginPage";
import ProjectsPage from "./pages/projects/ProjectsPage";
import PlanPage from "./pages/agent/PlanPage";
import DesignPage from "./pages/agent/DesignPage";
import CodePage from "./pages/agent/CodePage";
import TestPage from "./pages/agent/TestPage";
import QaPage from "./pages/agent/QaPage";
import DeployPage from "./pages/agent/DeployPage";
import CurrentAgent from "./pages/agent/CurrentAgent";
import RunsPage from "./pages/runs/RunsPage";
import ChangeRequestsPage from "./pages/changerequests/ChangeRequestsPage";
import MembersPage from "./pages/members/MembersPage";
import ApprovalsPage from "./pages/approvals/ApprovalsPage";
import ApprovalDetailPage from "./pages/approvaldetail/ApprovalDetailPage";
import NotFound from "./pages/notfound/NotFound";

// 프로젝트를 고르면 지금 일이 있는 에이전트 화면이 열린다.
const router = createBrowserRouter([
  {
    path: "/",
    errorElement: <NotFound />,
    children: [
      { index: true, element: <Navigate to="/projects" replace /> },
      { path: "login", element: <LoginPage /> },
      {
        // 로그인한 사용자만 보는 화면 (위쪽 줄 포함)
        element: <AppLayout />,
        children: [
          { path: "projects", element: <ProjectsPage /> },
          {
            path: "projects/:pid",
            element: <ProjectLayout />,
            children: [
              { index: true, element: <CurrentAgent /> },
              { path: "agents/A01", element: <PlanPage /> },
              { path: "agents/A02", element: <DesignPage /> },
              { path: "agents/A03", element: <CodePage /> },
              { path: "agents/A04", element: <TestPage /> },
              { path: "agents/A06", element: <QaPage /> },
              { path: "agents/A05", element: <DeployPage /> },
              // 예전 주소 (이미 보낸 Slack·Notion 링크)
              { path: "chat", element: <Navigate to="../agents/A01" replace /> },
              { path: "planning", element: <Navigate to="../agents/A01" replace /> },
              { path: "runs", element: <RunsPage /> },
              { path: "runs/:rid", element: <RunsPage /> },
              { path: "changes", element: <ChangeRequestsPage /> },
              { path: "changes/:cid", element: <ChangeRequestsPage /> },
              { path: "members", element: <MembersPage /> },
            ],
          },
          { path: "approvals", element: <ApprovalsPage /> },
          { path: "approvals/:aid", element: <ApprovalDetailPage /> },
        ],
      },
    ],
  },
]);

export default function App() {
  return <RouterProvider router={router} />;
}
