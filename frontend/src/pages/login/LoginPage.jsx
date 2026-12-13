import { useContext, useState } from "react";
import { Navigate, useLocation, useNavigate } from "react-router-dom";
import { AuthContext } from "../../context/AuthContext";
import Button from "../../components/button/Button";
import Icon from "../../components/icon/Icon";
import styles from "./LoginPage.module.css";

// 로그인
export default function LoginPage() {
  const { me, login } = useContext(AuthContext);
  const navigate = useNavigate();
  const location = useLocation();
  // 로그인 전에 열려던 화면. 이 사이트 안의 주소만 받는다
  const from = location.state?.from;
  const next = typeof from === "string" && from.startsWith("/") && !from.startsWith("//") && from !== "/login" ? from : "/projects";
  const [inputs, setInputs] = useState({ login_id: "", password: "" });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  if (me) return <Navigate to={next} replace />;

  const handleChange = (e) => {
    const { name, value } = e.target;
    setInputs((prev) => ({ ...prev, [name]: value }));
  };

  const handleSubmit = async (e) => {
    e.preventDefault();
    if (inputs.login_id.trim().length === 0 || inputs.password.length === 0) return;
    setBusy(true);
    setError("");
    try {
      await login(inputs.login_id.trim(), inputs.password);
      navigate(next, { replace: true });
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={styles.page}>
      <div className={styles.brand}>
        <Icon name="orbit" size={27} />
        Orbit
      </div>
      <form className={styles.form} onSubmit={handleSubmit}>
        <h1 className={styles.title}>로그인</h1>
        <label className={styles.field}>
          아이디
          <input
            name="login_id"
            value={inputs.login_id}
            onChange={handleChange}
            placeholder="아이디를 입력하세요"
            autoFocus
            autoComplete="username"
          />
        </label>
        <label className={styles.field}>
          비밀번호
          <input
            type="password"
            name="password"
            value={inputs.password}
            onChange={handleChange}
            placeholder="비밀번호를 입력하세요"
            autoComplete="current-password"
          />
        </label>
        {/* 피그마 "로그인 오류": 입력 칸 아래 빨간 글씨 한 줄 */}
        {error && <p className={styles.error} role="alert">{error}</p>}
        <Button block disabled={busy}>{busy ? "로그인 중…" : "로그인"}</Button>
      </form>
      {/* 기울어진 궤도 세 개와 그 위의 점 */}
      <svg className={styles.picture} viewBox="0 0 520 400" aria-hidden="true">
        <defs>
          <radialGradient id="login-glow">
            <stop offset="0" stopColor="#eef0fb" />
            <stop offset="1" stopColor="#ffffff" stopOpacity="0" />
          </radialGradient>
        </defs>
        <g transform="rotate(-27 260 200)">
          <ellipse cx="260" cy="200" rx="262" ry="160" className={styles.ring} />
          <ellipse cx="260" cy="200" rx="198" ry="118" className={styles.ring} />
          <ellipse cx="260" cy="200" rx="134" ry="78" fill="url(#login-glow)" className={styles.ring} />
          <circle cx="442" cy="85" r="7" className={styles.planet} />
          <circle cx="368" cy="246" r="4.500" className={styles.planet} />
          <circle cx="82" cy="250" r="8.500" className={styles.moon} />
        </g>
      </svg>
    </div>
  );
}
