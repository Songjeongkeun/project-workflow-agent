// 서버와 주고받는 공통 함수. 모든 요청은 /api로 시작하고 JSON을 쓴다.
// 실패하면 서버의 { detail } 메시지로 Error를 던진다. (error.status에 HTTP 상태를 담는다)

export const API_URL = "/api";
export const TOKEN_KEY = "orbit.token";

// 401이 오면 로그아웃시키는 함수 (AuthProvider가 등록한다)
let onUnauthorized = null;
export function setUnauthorizedHandler(fn) {
  onUnauthorized = fn;
}

// 실패 응답에서 보여 줄 메시지를 고른다 (422는 detail이 목록이라 공통 문구)
function errorMessage(data, status) {
  if (typeof data?.detail === "string") return data.detail;
  if (status === 422 || Array.isArray(data?.detail)) return "입력값을 확인해 주세요.";
  return `요청이 실패했습니다 (${status}).`;
}

async function request(method, path, body) {
  const headers = {};
  const token = localStorage.getItem(TOKEN_KEY);
  if (token) headers.Authorization = `Bearer ${token}`;
  // FormData(파일)는 브라우저가 Content-Type(경계 값 포함)을 직접 넣는다
  const isForm = body instanceof FormData;
  if (body !== undefined && !isForm) headers["Content-Type"] = "application/json";

  let response;
  try {
    response = await fetch(`${API_URL}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : isForm? body: JSON.stringify(body),
    });
  } catch {
    throw new Error("서버에 연결할 수 없습니다. 서버가 켜져 있는지 확인해 주세요.");
  }

  if (response.ok && response.headers.get("Content-Type") === "application/pdf") return response.blob();
  const data = response.status === 204 ? null : await response.json().catch(() => null);
  if (!response.ok) {
    if (response.status === 401 && path !== "/auth/login" && onUnauthorized) onUnauthorized();
    const error = new Error(errorMessage(data, response.status));
    error.status = response.status;
    throw error;
  }
  return data;
}

export const getJson = (path) => request("GET", path);
export const getBlob = getJson; // PDF는 파일로 돌려준다
export const postJson = (path, body = {}) => request("POST", path, body);
export const postForm = (path, form) => request("POST", path, form);
export const patchJson = (path, body) => request("PATCH", path, body);
