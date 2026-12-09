import { AGENTS } from "../../utils/agents";
import styles from "./Scene.module.css";

// 빈 화면에 놓는 그림. 궤도 위에 그 화면에서 나올 결과물을 올린다.
// 결과물은 모두 160 x 120 칸 안에 그린다.
const bar = (x, y, width, className, height = 5) => <rect key={`${x}-${y}`} x={x} y={y} width={width} height={height} rx={height / 2} className={className} />;
const tick = (x, y) => <path key={`t${y}`} d={`M${x} ${y}l4 4 8-9`} className={styles.tick} />;

const THINGS = {
  // 기획서: 기능 이름과 완료 조건
  A01: (
    <>
      <rect x="34" y="2" width="92" height="116" rx="3" className={styles.paper} />
      {bar(46, 15, 46, styles.ink, 8)}
      {bar(46, 29, 64, styles.soft)}
      {[46, 70, 94].map((y) => [
        <path key={y} d={`M46 ${y - 5}H114`} className={styles.rule} />,
        bar(46, y + 2, 16, styles.violet),
        bar(70, y + 2, 44, styles.soft),
        bar(70, y + 11, 32, styles.soft),
      ])}
    </>
  ),
  // 화면: 큰 화면과 휴대폰 화면
  A02: (
    <>
      <rect x="6" y="12" width="122" height="88" rx="4" className={styles.paper} />
      <path d="M6 16a4 4 0 0 1 4-4H124a4 4 0 0 1 4 4V34H6Z" className={styles.lilac} />
      {bar(18, 46, 48, styles.ink, 7)}
      {bar(18, 60, 70, styles.soft)}
      {bar(18, 69, 58, styles.soft)}
      <rect x="18" y="81" width="32" height="11" rx="3" className={styles.violet} />
      <rect x="108" y="36" width="46" height="82" rx="7" className={styles.paper} />
      <rect x="114" y="46" width="34" height="24" rx="2" className={styles.lilac} />
      {bar(114, 77, 26, styles.soft)}
      {bar(114, 86, 34, styles.soft)}
      <rect x="114" y="98" width="34" height="11" rx="3" className={styles.violet} />
    </>
  ),
  // 코드: 들여쓴 줄과 새로 쓴 줄
  A03: (
    <>
      <rect x="10" y="10" width="140" height="102" rx="5" className={styles.night} />
      <path d="M11 62H149V88H11Z" className={styles.added} />
      {bar(24, 24, 22, styles.lilac)}
      {bar(52, 24, 46, styles.dim)}
      {bar(34, 37, 34, styles.dim)}
      {bar(74, 37, 28, styles.lilac)}
      {bar(34, 50, 56, styles.dim)}
      {bar(44, 66, 26, styles.lilac)}
      {bar(76, 66, 52, styles.bright)}
      {bar(44, 79, 60, styles.bright)}
      {bar(24, 97, 16, styles.dim)}
    </>
  ),
  // 검사표: 조건마다 통과 표시
  A04: (
    <>
      <rect x="18" y="8" width="124" height="106" rx="3" className={styles.paper} />
      {[24, 48, 72, 96].map((y, i) => [
        bar(32, y - 2, [58, 44, 64, 50][i], styles.soft, 6),
        tick(114, y + 1),
        i < 3 && <path key={`r${y}`} d={`M32 ${y + 13}H128`} className={styles.rule} />,
      ])}
    </>
  ),
  // 실제 화면 위의 돋보기: 눌러 보다가 찾은 결함 한 줄
  A06: (
    <>
      <rect x="6" y="8" width="118" height="92" rx="4" className={styles.paper} />
      <path d="M6 22H124" className={styles.rule} />
      {bar(14, 13, 30, styles.soft)}
      {bar(18, 34, 46, styles.ink, 7)}
      {bar(18, 50, 76, styles.soft)}
      {bar(18, 61, 60, styles.soft)}
      <rect x="18" y="74" width="34" height="11" rx="3" className={styles.violet} />
      <circle cx="104" cy="78" r="27" className={styles.lens} />
      <circle cx="104" cy="78" r="27" className={styles.seal} />
      {bar(88, 74, 32, styles.ink, 7)}
      <rect x="122" y="99" width="34" height="11" rx="5.5" transform="rotate(45 122 99)" className={styles.night} />
    </>
  ),
  // 서버 위에서 도는 서비스
  A05: (
    <>
      <rect x="20" y="4" width="120" height="76" rx="4" className={styles.paper} />
      <path d="M20 18H140" className={styles.rule} />
      {bar(28, 9, 44, styles.soft)}
      <rect x="21" y="19" width="118" height="30" className={styles.violet} />
      {bar(32, 31, 50, styles.white, 7)}
      {bar(32, 58, 70, styles.soft)}
      {bar(32, 67, 46, styles.soft)}
      {[86, 102].map((y) => [
        <rect key={y} x="10" y={y} width="140" height="13" rx="3" className={styles.night} />,
        <circle key={`c${y}`} cx="20" cy={y + 6.5} r="2.500" className={styles.lilac} />,
        bar(112, y + 4.5, 28, styles.dim, 4),
      ])}
    </>
  ),
  // 결재란에 도장이 모두 찍힌 문서
  approvals: (
    <>
      <rect x="22" y="4" width="116" height="112" rx="3" className={styles.paper} />
      <path d="M54 14H128V46H54ZM78.700 14V46M103.300 14V46" className={styles.grid} />
      {[66.4, 91, 115.6].map((x) => (
        <g key={x}>
          <circle cx={x} cy="30" r="9" className={styles.seal} />
          <path d={`M${x - 4} 30l3 3 5-6`} className={styles.sealTick} />
        </g>
      ))}
      {bar(34, 60, 54, styles.ink, 8)}
      {[77, 88, 99].map((y, i) => bar(34, y, [92, 80, 60][i], styles.soft))}
    </>
  ),
  // 한 줄을 지우고 새로 쓴 문서
  changes: (
    <>
      <rect x="26" y="4" width="108" height="112" rx="3" className={styles.paper} />
      {bar(40, 18, 50, styles.ink, 8)}
      {bar(40, 38, 80, styles.soft)}
      {bar(40, 54, 68, styles.soft)}
      <path d="M36 56.500H112" className={styles.strike} />
      <rect x="27" y="66" width="106" height="17" className={styles.lilac} />
      {bar(40, 72, 74, styles.violet)}
      {bar(40, 93, 80, styles.soft)}
      {bar(40, 103, 52, styles.soft)}
    </>
  ),
  // 쌓인 실행 기록
  runs: (
    <>
      {[10, 46, 82].map((y, i) => (
        <g key={y}>
          <rect x="10" y={y} width="140" height="30" rx="3" className={styles.paper} />
          <path d={`M26 ${y + 15}H134`} className={styles.rule} />
          {[26, 53, 80, 107, 134].map((x, j) => (
            <circle key={x} cx={x} cy={y + 15} r="4.500" className={j < 5 - i * 2 ? styles.violet : styles.lilac} />
          ))}
        </g>
      ))}
    </>
  ),
};

// thing = 결과물 하나. moving이면 작은 점이 궤도를 돈다 (에이전트가 일하는 중)
export default function Scene({ thing, moving }) {
  return (
    <svg viewBox="0 0 560 250" className={styles.scene} aria-hidden="true">
      <path d="M0 236Q280 4 560 236" className={styles.path} />
      <path d="M96 250Q280 92 464 250" className={styles.path} />
      {[70, 490].map((x) => (
        <circle key={x} cx={x} cy="185" r="5" className={styles.stop} />
      ))}
      {moving && <circle r="7" className={styles.mover} />}
      <g transform="translate(152 20) scale(1.600)">{THINGS[thing]}</g>
    </svg>
  );
}

// 여섯 단계를 한 궤도에 올린 그림. 첫 프로젝트를 만들기 전에 무엇을 하는지 보여 준다
const WORK = {
  A01: "명세서를 읽고 기획서를 씁니다",
  A02: "Figma에 화면을 그립니다",
  A03: "승인한 화면대로 코드를 씁니다",
  A04: "완료 조건을 하나씩 검사합니다",
  A06: "실제 화면을 눌러 보고 결함을 이슈로 남깁니다",
  A05: "승인하면 서버에 올립니다",
};
export function Journey() {
  return (
    <div className={styles.journey}>
      <svg viewBox="0 0 1000 236" aria-hidden="true">
        <path d="M0 226Q500 -14 1000 226" className={styles.path} />
        {AGENTS.map((a, i) => {
          const t = (i + 0.5) / AGENTS.length;
          return (
            <g key={a.id} transform={`translate(${t * 1000 - 64} ${226 - 480 * t * (1 - t) - 48}) scale(0.800)`}>
              {THINGS[a.id]}
            </g>
          );
        })}
      </svg>
      <ol>
        {AGENTS.map((a) => (
          <li key={a.id}>
            <b>{a.name}</b>
            <span>{WORK[a.id]}</span>
          </li>
        ))}
      </ol>
    </div>
  );
}
