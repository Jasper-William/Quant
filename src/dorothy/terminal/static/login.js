const login = document.querySelector('#login');
login.addEventListener('submit', async event => {
  event.preventDefault();
  const password = document.querySelector('#password');
  const result = document.querySelector('#login-result');
  const button = login.querySelector('button');
  button.disabled = true;
  result.textContent = '验证中…';
  try {
    const response = await fetch('/terminal/session', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({password: password.value}),
    });
    password.value = '';
    if (response.ok) {
      window.location.replace('/terminal');
      return;
    }
    result.textContent = (await response.json()).error || '登录失败';
  } catch {
    result.textContent = '本机 API 暂时不可用';
  } finally {
    button.disabled = false;
  }
});
