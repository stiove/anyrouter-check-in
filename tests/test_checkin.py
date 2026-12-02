import asyncio
import gzip
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import pytest
from dotenv import dotenv_values

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import checkin

REQUIRED_ACCOUNT_FIELDS = {
	'ANYROUTER_ACCOUNTS': ('username', 'password'),
	'AGENTROUTER_ACCOUNTS': ('email', 'password'),
}


def run_async(coro):
	return asyncio.run(coro)


@pytest.fixture(autouse=True)
def isolate_checkin_proxy(monkeypatch):
	monkeypatch.delenv('CHECKIN_PROXY', raising=False)


@pytest.mark.parametrize('proxy', ['', '   ', 'http://127.0.0.1:40000', ' https://proxy.example.com:8443 '])
def test_checkin_proxy_accepts_empty_or_http_address(monkeypatch, proxy):
	monkeypatch.setenv('CHECKIN_PROXY', proxy)
	assert checkin.get_checkin_proxy() == (proxy.strip() or None)


@pytest.mark.parametrize(
	'proxy',
	[
		'socks5://127.0.0.1:40000',
		'http://',
		'http://127.0.0.1:invalid',
		'http://user:private-password@127.0.0.1:40000',
		'http://127.0.0.1:40000/path',
		'http://127.0.0.1:40000?password=private-password',
		'http://127.0.0.1:40000#fragment',
	],
)
def test_checkin_proxy_rejects_invalid_configuration_without_exposing_value(monkeypatch, proxy):
	monkeypatch.setenv('CHECKIN_PROXY', proxy)
	with pytest.raises(ValueError, match='CHECKIN_PROXY') as error:
		checkin.get_checkin_proxy()
	assert proxy not in str(error.value)
	assert 'private-password' not in str(error.value)


@pytest.mark.parametrize('proxy_status', [200, 502])
def test_anyrouter_requests_use_the_proxy_without_bypassing_failures(monkeypatch, proxy_status):
	"""用本地 HTTP 代理承接不可解析的目标域名，验证真实请求路径和 Cookie 隔离。"""
	requests: list[tuple[str, str, str]] = []
	account = {'username': 'account', 'password': 'private-password'}
	waf_cookies = {name: 'waf-cookie' for name in checkin.WAF_COOKIE_NAMES}
	monkeypatch.setattr(checkin, 'ANYROUTER_BASE_URL', 'http://router.invalid')

	async def handle_proxy(reader, writer):
		try:
			head = (await reader.readuntil(b'\r\n\r\n')).decode('ascii')
			request_line, *header_lines = head.split('\r\n')
			method, target, _ = request_line.split(' ', 2)
			headers = {
				key.lower(): value for key, value in (line.split(': ', 1) for line in header_lines if ': ' in line)
			}
			request_body = await reader.readexactly(int(headers.get('content-length', '0')))
			requests.append((method, target, headers.get('cookie', '')))
			data = {'quota': len(requests) * 500000, 'used_quota': 0}
			if target.endswith('/login'):
				assert json.loads(request_body) == account
				assert 'authorization' not in headers
				data = {'access_token': 'account-token'}
			elif len(requests) > 1:
				assert headers['authorization'] == 'Bearer account-token'
			body = json.dumps({'success': proxy_status == 200, 'data': data}).encode('utf-8')
			writer.write(
				f'HTTP/1.1 {proxy_status} Proxy response\r\nContent-Type: application/json\r\n'
				f'Content-Length: {len(body)}\r\nConnection: close\r\n\r\n'.encode('ascii')
				+ body
			)
			await writer.drain()
		finally:
			writer.close()
			await writer.wait_closed()

	async def exercise_requests():
		server = await asyncio.start_server(handle_proxy, '127.0.0.1', 0)
		async with server:
			port = server.sockets[0].getsockname()[1]
			monkeypatch.setenv('CHECKIN_PROXY', f'http://127.0.0.1:{port}')
			valid = await checkin.validate_waf_cookies(waf_cookies)
			if proxy_status != 200:
				assert valid is False
				return
			assert valid is True
			result = await checkin.check_in_account(account, 0, waf_cookies)
			assert result['success'] is True

	run_async(exercise_requests())
	assert requests
	assert all(target.startswith('http://router.invalid/api/user/') for _, target, _ in requests)
	if proxy_status == 200:
		assert len(requests) == 5
		assert requests[1][:2] == ('POST', 'http://router.invalid/api/user/login')
		assert requests[3][:2] == ('POST', 'http://router.invalid/api/user/checkin')
		assert all('session=' not in cookie for _, _, cookie in requests)
	else:
		assert len(requests) == 1


@pytest.mark.parametrize('proxy', ['', 'http://127.0.0.1:40000'])
def test_both_platform_browsers_use_the_checkin_proxy(monkeypatch, proxy):
	monkeypatch.setenv('CHECKIN_PROXY', proxy)
	playwright = MagicMock()
	launch = AsyncMock()
	playwright.return_value.__aenter__.return_value.chromium.launch = launch
	monkeypatch.setattr(checkin, 'async_playwright', playwright)
	monkeypatch.setattr(checkin, 'load_waf_cache', MagicMock(return_value=None))
	monkeypatch.setattr(checkin, 'save_waf_cache', MagicMock())
	monkeypatch.setattr(
		checkin, 'get_single_waf_cookies', AsyncMock(return_value={name: 'waf' for name in checkin.WAF_COOKIE_NAMES})
	)
	monkeypatch.setattr(
		checkin,
		'check_in_agentrouter_account',
		AsyncMock(
			return_value=checkin.make_result(
				success=True, account_index=0, provider='AgentRouter', account_name='测试账号'
			)
		),
	)
	run_async(checkin.get_all_waf_cookies(1))
	run_async(checkin.run_agentrouter_checkins([{'email': 'user@example.com', 'password': 'password'}]))
	assert launch.await_count == 2
	assert [call.kwargs['proxy'] for call in launch.await_args_list] == [{'server': proxy} if proxy else None] * 2
	assert launch.return_value.close.await_count == 2


class FakeAsyncClient:
	instances: list['FakeAsyncClient'] = []

	def __init__(self, *args, cookies=None, **kwargs):
		self.cookies = dict(cookies or {})
		self.args = args
		self.kwargs = kwargs
		FakeAsyncClient.instances.append(self)

	async def __aenter__(self):
		return self

	async def __aexit__(self, exc_type, exc, tb):
		return False


def test_check_in_account_isolates_tokens_and_waf_cookies():
	FakeAsyncClient.instances = []
	call_counts: defaultdict[str, int] = defaultdict(int)
	seen_requests: list[tuple[str, str, str]] = []

	async def fake_login(client, account, account_name):
		assert 'session' not in client.cookies
		return checkin.build_headers(f'token-{account["username"]}')

	async def fake_get_user_info(client, headers, account_name):
		await asyncio.sleep(0)
		call_counts[account_name] += 1
		seen_requests.append((account_name, headers['Authorization'], client.cookies['acw_tc']))
		quota = 10.0 if call_counts[account_name] == 1 else 11.0
		return {'quota': quota, 'used_quota': 0.0}, f'余额 {quota}'

	async def fake_do_checkin_request(client, headers, account_name):
		await asyncio.sleep(0)
		seen_requests.append((f'{account_name}-checkin', headers['Authorization'], client.cookies['acw_tc']))
		return True, None

	async def run_accounts():
		return await asyncio.gather(
			checkin.check_in_account(
				{'username': 'user-1', 'password': 'password-1'},
				0,
				{'acw_tc': 'fresh-waf', 'cdn_sec_tc': 'fresh-cdn', 'acw_sc__v2': 'fresh-v2', 'session': 'ignored'},
			),
			checkin.check_in_account(
				{'username': 'user-2', 'password': 'password-2'},
				1,
				{'acw_tc': 'fresh-waf', 'cdn_sec_tc': 'fresh-cdn', 'acw_sc__v2': 'fresh-v2'},
			),
		)

	with (
		patch('checkin.httpx2.AsyncClient', FakeAsyncClient),
		patch('checkin.login_anyrouter', fake_login),
		patch('checkin.get_user_info', fake_get_user_info),
		patch('checkin.do_checkin_request', fake_do_checkin_request),
	):
		results = run_async(run_accounts())

	assert len(FakeAsyncClient.instances) == 2
	assert all('session' not in client.cookies for client in FakeAsyncClient.instances)
	assert all(client.cookies['acw_tc'] == 'fresh-waf' for client in FakeAsyncClient.instances)
	assert all(client.kwargs['http2'] is True for client in FakeAsyncClient.instances)
	assert all(client.kwargs['timeout'] == checkin.DEFAULT_TIMEOUT for client in FakeAsyncClient.instances)
	assert all(result['success'] for result in results)
	assert ('账号 1', 'Bearer token-user-1', 'fresh-waf') in seen_requests
	assert ('账号 2', 'Bearer token-user-2', 'fresh-waf') in seen_requests
	assert ('账号 1-checkin', 'Bearer token-user-1', 'fresh-waf') in seen_requests
	assert ('账号 2-checkin', 'Bearer token-user-2', 'fresh-waf') in seen_requests


def test_load_account_configs_allow_either_provider(monkeypatch):
	monkeypatch.delenv('ANYROUTER_ACCOUNTS', raising=False)
	monkeypatch.setenv(
		'AGENTROUTER_ACCOUNTS',
		'[{"name":"Agent 主账号","email":"user@example.com","password":"secret"}]',
	)

	assert checkin.load_accounts() == []
	assert checkin.load_agentrouter_accounts() == [
		{'name': 'Agent 主账号', 'email': 'user@example.com', 'password': 'secret'}
	]


def test_load_account_configs_reject_non_string_credentials(monkeypatch):
	monkeypatch.setenv('AGENTROUTER_ACCOUNTS', '[{"email":123,"password":"secret"}]')

	assert checkin.load_agentrouter_accounts() is None

	monkeypatch.setenv('AGENTROUTER_ACCOUNTS', '[{"name":123,"email":"user@example.com","password":"secret"}]')

	assert checkin.load_agentrouter_accounts() is None

	monkeypatch.setenv('AGENTROUTER_ACCOUNTS', '[{"name":null,"email":"user@example.com","password":"secret"}]')

	assert checkin.load_agentrouter_accounts() is None


def test_load_anyrouter_accounts_requires_password_and_reports_legacy_config(monkeypatch, capsys):
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', '[{"username":"account","password":"secret"}]')
	assert checkin.load_accounts() == [{'username': 'account', 'password': 'secret'}]
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', '[{"cookies":{"session":"secret"},"api_user":"12345"}]')
	assert checkin.load_accounts() is None
	output = capsys.readouterr().out
	assert 'username/password' in output
	assert 'secret' not in output
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', '[{"username":"account","password":123}]')
	assert checkin.load_accounts() is None


def test_build_headers_uses_supported_content_encodings():
	assert checkin.build_headers('123')['Accept-Encoding'] == 'gzip, deflate'
	assert checkin.build_headers('123')['Authorization'] == 'Bearer 123'
	assert 'new-api-user' not in checkin.build_headers('123')
	assert 'Authorization' not in checkin.build_headers()


@pytest.mark.parametrize(
	'status_code, payload, expected_error',
	[
		(401, {'success': False, 'message': 'secret-password'}, '登录失败'),
		(200, {'success': False, 'data': {'access_token': 'private-token'}}, '登录失败'),
		(200, {'success': 'true', 'data': {'access_token': 'private-token'}}, '登录失败'),
		(200, {'success': True, 'data': None}, '缺少认证数据'),
		(200, {'success': True, 'data': {'require_2fa': True}}, '两步验证'),
		(200, {'success': True, 'data': {'id': 123}}, '缺少 access_token'),
		(200, {'success': True, 'data': {'access_token': ' '}}, '缺少 access_token'),
	],
)
def test_anyrouter_login_failure_stops_checkin_without_leaking_credentials(
	monkeypatch, capsys, status_code, payload, expected_error
):
	client_class = httpx2.AsyncClient
	requests = []

	def handle(request):
		requests.append(request)
		return httpx2.Response(status_code, json=payload)

	monkeypatch.setattr(
		checkin.httpx2, 'AsyncClient', lambda **kwargs: client_class(transport=httpx2.MockTransport(handle), **kwargs)
	)
	result = run_async(
		checkin.check_in_account(
			{'username': 'account', 'password': 'secret-password'},
			0,
			{name: 'waf' for name in checkin.WAF_COOKIE_NAMES},
		)
	)
	assert checkin.get_result_status(result) == 'failed'
	assert expected_error in result['error']
	assert [request.url.path for request in requests] == ['/api/user/login']
	assert 'secret-password' not in str(result) + capsys.readouterr().out
	assert 'private-token' not in str(result)


@pytest.mark.parametrize('message', ['Already checked in today', '已经签到过了', '今日已签到'])
def test_new_checkin_duplicate_response_is_skipped(monkeypatch, message):
	client_class = httpx2.AsyncClient

	def handle(request):
		if request.url.path == '/api/user/login':
			return httpx2.Response(200, json={'success': True, 'data': {'access_token': 'token'}})
		assert request.headers['authorization'] == 'Bearer token'
		if request.url.path == '/api/user/self':
			return httpx2.Response(200, json={'success': True, 'data': {'quota': 500000, 'used_quota': 0}})
		assert request.url.path == '/api/user/checkin'
		return httpx2.Response(200, json={'success': False, 'message': message})

	monkeypatch.setattr(
		checkin.httpx2, 'AsyncClient', lambda **kwargs: client_class(transport=httpx2.MockTransport(handle), **kwargs)
	)
	result = run_async(
		checkin.check_in_account(
			{'username': 'account', 'password': 'password'},
			0,
			{name: 'waf' for name in checkin.WAF_COOKIE_NAMES},
		)
	)
	assert checkin.get_result_status(result) == 'skipped'
	assert checkin.get_run_exit_code(0, 0) == 0


def test_anyrouter_batch_survives_an_account_exception(monkeypatch):
	monkeypatch.setattr(checkin, 'get_all_waf_cookies', AsyncMock(return_value=[{}, {}]))

	async def fake_checkin(account, index, waf):
		if index == 0:
			raise ValueError('sensitive-response')
		return checkin.make_result(success=True, account_index=index, provider='AnyRouter', account_name='second')

	monkeypatch.setattr(checkin, 'check_in_account', fake_checkin)
	results = run_async(
		checkin.run_anyrouter_checkins(
			[
				{'username': 'first', 'password': 'password'},
				{'username': 'second', 'password': 'password'},
			]
		)
	)
	assert [checkin.get_result_status(result) for result in results] == ['failed', 'success']
	assert 'sensitive-response' not in str(results)


def test_parse_anyrouter_json_reports_waf_html_response():
	response = httpx2.Response(
		200,
		headers={'Content-Type': 'text/html; charset=utf-8', 'Content-Encoding': 'gzip'},
		content=gzip.compress(b'<html><script>WAF challenge</script></html>'),
		request=httpx2.Request('GET', 'https://anyrouter.top/api/user/self'),
	)

	with pytest.raises(RuntimeError, match=r'/api/user/self 返回WAF/网关 HTML .*Content-Type text/html'):
		checkin.parse_anyrouter_json(response, '/api/user/self')


def test_save_notification_state_creates_parent_directory(tmp_path, monkeypatch):
	state_path = tmp_path / 'nested' / 'state.json'
	monkeypatch.setattr(checkin, 'NOTIFICATION_STATE_FILE', state_path)

	checkin.save_notification_state({'date': '2026-08-21', 'notified_successes': ['key']})

	assert state_path.exists()
	assert json.loads(state_path.read_text(encoding='utf-8'))['notified_successes'] == ['key']


def test_do_checkin_request_retries_retryable_status_and_honors_retry_after(monkeypatch):
	class FakeClient:
		def __init__(self):
			self.calls = 0

		async def request(self, method, url, headers, timeout):
			assert method == 'POST'
			self.calls += 1
			request = httpx2.Request('POST', url, headers=headers)
			if self.calls == 1:
				return httpx2.Response(503, headers={'Retry-After': '4'}, request=request)
			return httpx2.Response(200, json={'success': True}, request=request)

	delays: list[float] = []

	async def record_sleep(delay):
		delays.append(delay)

	monkeypatch.setattr(checkin.asyncio, 'sleep', record_sleep)
	client = FakeClient()
	success, error = run_async(checkin.do_checkin_request(cast(Any, client), checkin.build_headers('12345'), '账号 1'))

	assert success is True
	assert error is None
	assert client.calls == 2
	assert delays == [4.0]


@pytest.mark.parametrize('method, endpoint', [('GET', '/api/user/self'), ('POST', '/api/user/checkin')])
@pytest.mark.parametrize(
	'status_code, content_type', [(200, 'text/html'), (200, 'application/json'), (403, 'text/html')]
)
def test_anyrouter_request_refreshes_waf_without_replacing_account_cookies(
	monkeypatch, method, endpoint, status_code, content_type
):
	fresh_waf = {name: f'fresh-{name}' for name in checkin.WAF_COOKIE_NAMES}
	refresh = AsyncMock(return_value=[{**fresh_waf, 'session': 'must-not-replace-account'}])
	sleep = AsyncMock()
	monkeypatch.setattr(checkin, 'get_all_waf_cookies', refresh)
	monkeypatch.setattr(checkin.asyncio, 'sleep', sleep)
	requests = []

	def handle(request):
		requests.append(request)
		if len(requests) == 1:
			return httpx2.Response(
				status_code, text='<html>WAF challenge</html>', headers={'Content-Type': content_type}
			)
		return httpx2.Response(200, json={'success': True})

	async def exercise():
		cookies = {'session': 'account-session', 'preference': 'keep-me', **{name: 'old' for name in fresh_waf}}
		async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle), cookies=cookies) as client:
			for name in fresh_waf:
				client.cookies.set(name, 'scoped-old', domain='anyrouter.top', path='/')
			response = await checkin.request_anyrouter(client, method, endpoint, checkin.build_headers('123'), '账号 1')
			assert response.json()['success'] is True
			assert client.cookies['session'] == 'account-session'
			assert client.cookies['preference'] == 'keep-me'
			for name, value in fresh_waf.items():
				assert client.cookies[name] == value
				assert sum(cookie.name == name for cookie in client.cookies.jar) == 1

	run_async(exercise())
	assert len(requests) == 2
	assert all(request.method == method and request.url.path == endpoint for request in requests)
	assert 'session=account-session' in requests[1].headers['cookie']
	assert 'old' not in requests[1].headers['cookie']
	refresh.assert_awaited_once_with(1, force_refresh=True)
	sleep.assert_awaited_once_with(1.0)


def test_do_checkin_request_stops_after_persistent_waf_html(monkeypatch):
	refresh = AsyncMock(return_value=[{name: 'fresh' for name in checkin.WAF_COOKIE_NAMES}])
	sleep = AsyncMock()
	monkeypatch.setattr(checkin, 'get_all_waf_cookies', refresh)
	monkeypatch.setattr(checkin.asyncio, 'sleep', sleep)
	requests = []

	def handle(request):
		requests.append(request)
		return httpx2.Response(200, text='<html>WAF challenge</html>', headers={'Content-Type': 'text/html'})

	async def exercise():
		async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
			return await checkin.do_checkin_request(client, checkin.build_headers('123'), '账号 1')

	success, error = run_async(exercise())
	assert success is False
	assert error and '/api/user/checkin 返回WAF/网关 HTML' in error and 'Content-Type text/html' in error
	assert len(requests) == checkin.MAX_RETRIES
	assert refresh.await_count == checkin.MAX_RETRIES - 1
	assert [call.args[0] for call in sleep.await_args_list] == [1.0, 2.0]


@pytest.mark.parametrize('refresh_error', [None, RuntimeError('browser unavailable')])
def test_do_checkin_request_preserves_waf_diagnostic_when_refresh_fails(monkeypatch, refresh_error):
	refresh = AsyncMock(return_value=[None], side_effect=refresh_error)
	monkeypatch.setattr(checkin, 'get_all_waf_cookies', refresh)
	monkeypatch.setattr(checkin.asyncio, 'sleep', AsyncMock())
	requests = []

	def handle(request):
		requests.append(request)
		return httpx2.Response(200, text='<html>WAF challenge</html>', headers={'Content-Type': 'text/html'})

	async def exercise():
		async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
			return await checkin.do_checkin_request(client, checkin.build_headers('123'), '账号 1')

	success, error = run_async(exercise())
	assert success is False
	assert error and '/api/user/checkin 返回WAF/网关 HTML' in error and '刷新 WAF cookies 失败' in error
	assert len(requests) == 1
	refresh.assert_awaited_once_with(1, force_refresh=True)


@pytest.mark.parametrize(
	'status_code, payload, expected_error',
	[(401, {'success': False}, '访问令牌失效'), (200, {'success': False, 'message': '今日已签到'}, '今日已签到')],
)
def test_do_checkin_request_does_not_refresh_waf_for_business_errors(monkeypatch, status_code, payload, expected_error):
	refresh = AsyncMock()
	sleep = AsyncMock()
	monkeypatch.setattr(checkin, 'get_all_waf_cookies', refresh)
	monkeypatch.setattr(checkin.asyncio, 'sleep', sleep)
	requests = []

	def handle(request):
		requests.append(request)
		return httpx2.Response(status_code, json=payload)

	async def exercise():
		async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
			return await checkin.do_checkin_request(client, checkin.build_headers('123'), '账号 1')

	success, error = run_async(exercise())
	assert success is False
	assert error and expected_error in error
	assert len(requests) == 1
	refresh.assert_not_awaited()
	sleep.assert_not_awaited()


def test_check_in_account_retries_balance_read_without_repeating_sign_in(monkeypatch):
	client_class = httpx2.AsyncClient
	methods = []
	get_count = 0

	def handle(request):
		nonlocal get_count
		methods.append(request.method)
		if request.url.path == '/api/user/login':
			return httpx2.Response(200, json={'success': True, 'data': {'access_token': 'account-token'}})
		assert request.headers['Authorization'] == 'Bearer account-token'
		if request.method == 'POST':
			return httpx2.Response(200, json={'success': True})
		get_count += 1
		if get_count == 2:
			return httpx2.Response(200, text='<html>WAF challenge</html>', headers={'Content-Type': 'text/html'})
		quota = 10 if get_count == 1 else 35
		return httpx2.Response(
			200, json={'success': True, 'data': {'quota': quota * checkin.QUOTA_PER_UNIT, 'used_quota': 0}}
		)

	monkeypatch.setattr(
		checkin.httpx2, 'AsyncClient', lambda **kwargs: client_class(transport=httpx2.MockTransport(handle), **kwargs)
	)
	monkeypatch.setattr(
		checkin, 'get_all_waf_cookies', AsyncMock(return_value=[{name: 'fresh' for name in checkin.WAF_COOKIE_NAMES}])
	)
	monkeypatch.setattr(checkin.asyncio, 'sleep', AsyncMock())
	result = run_async(
		checkin.check_in_account(
			{'username': 'account', 'password': 'password'},
			0,
			{name: 'old' for name in checkin.WAF_COOKIE_NAMES},
		)
	)
	assert result['success'] is True
	assert result['balance_before'] == {'quota': 10, 'used_quota': 0}
	assert result['balance_after'] == {'quota': 35, 'used_quota': 0}
	assert methods == ['POST', 'GET', 'POST', 'GET', 'GET']


@pytest.mark.parametrize(
	'status_code, payload, valid',
	[
		(401, {'success': False}, True),
		(200, {'success': True}, True),
		(403, {'success': False}, False),
		(200, [], False),
		(200, {}, False),
	],
)
def test_validate_waf_cookies_requires_business_json_without_account_credentials(
	monkeypatch, status_code, payload, valid
):
	client_class = httpx2.AsyncClient
	requests = []

	def handle(request):
		requests.append(request)
		return httpx2.Response(status_code, json=payload)

	monkeypatch.setattr(
		checkin.httpx2, 'AsyncClient', lambda **kwargs: client_class(transport=httpx2.MockTransport(handle), **kwargs)
	)
	assert (
		run_async(
			checkin.validate_waf_cookies(
				{**{name: 'waf' for name in checkin.WAF_COOKIE_NAMES}, 'session': 'do-not-send'}
			)
		)
		is valid
	)
	assert len(requests) == 1
	assert requests[0].method == 'GET' and requests[0].url.path == '/api/user/self'
	assert 'new-api-user' not in requests[0].headers
	assert 'session' not in requests[0].headers.get('cookie', '')


def test_validate_waf_cookies_rejects_html(monkeypatch):
	client_class = httpx2.AsyncClient
	transport = httpx2.MockTransport(
		lambda request: httpx2.Response(200, text='<html>WAF</html>', headers={'Content-Type': 'text/html'})
	)
	monkeypatch.setattr(checkin.httpx2, 'AsyncClient', lambda **kwargs: client_class(transport=transport, **kwargs))
	assert run_async(checkin.validate_waf_cookies({name: 'waf' for name in checkin.WAF_COOKIE_NAMES})) is False


def test_get_single_waf_cookies_rejects_complete_but_blocked_cookies(monkeypatch):
	context = AsyncMock()
	context.cookies.return_value = [{'name': name, 'value': 'waf'} for name in checkin.WAF_COOKIE_NAMES]
	context.new_page.return_value.context = context
	browser = AsyncMock()
	browser.new_context.return_value = context
	validate = AsyncMock(return_value=False)
	monkeypatch.setattr(checkin, 'validate_waf_cookies', validate)
	assert run_async(checkin.get_single_waf_cookies(browser, '账号 1')) is None
	validate.assert_awaited_once()
	context.close.assert_awaited_once()


@pytest.mark.parametrize('force_refresh, cache_valid', [(False, True), (False, False), (True, True)])
def test_get_all_waf_cookies_validates_cache_and_bypasses_it_on_refresh(monkeypatch, force_refresh, cache_valid):
	cached = {name: 'cached' for name in checkin.WAF_COOKIE_NAMES}
	fresh = {name: 'fresh' for name in checkin.WAF_COOKIE_NAMES}
	load_cache = MagicMock(return_value=cached)
	validate = AsyncMock(return_value=cache_valid)
	get_single = AsyncMock(return_value=fresh)
	save_cache = MagicMock()
	playwright = MagicMock()
	launch = AsyncMock()
	playwright.return_value.__aenter__.return_value.chromium.launch = launch
	monkeypatch.setattr(checkin, 'load_waf_cache', load_cache)
	monkeypatch.setattr(checkin, 'validate_waf_cookies', validate)
	monkeypatch.setattr(checkin, 'get_single_waf_cookies', get_single)
	monkeypatch.setattr(checkin, 'save_waf_cache', save_cache)
	monkeypatch.setattr(checkin, 'async_playwright', playwright)
	result = run_async(checkin.get_all_waf_cookies(2, force_refresh=force_refresh))
	if force_refresh:
		load_cache.assert_not_called()
		validate.assert_not_awaited()
	else:
		load_cache.assert_called_once()
		validate.assert_awaited_once_with(cached)
	if cache_valid and not force_refresh:
		assert result == [cached, cached]
		launch.assert_not_awaited()
		save_cache.assert_not_called()
	else:
		assert result == [fresh, fresh]
		get_single.assert_awaited_once()
		launch.return_value.close.assert_awaited_once()
		save_cache.assert_called_once_with(fresh)
	assert result[0] is not result[1]


@pytest.mark.parametrize('status_code', [200, 403])
def test_login_anyrouter_retries_waf_with_same_credentials(monkeypatch, status_code):
	requests = []
	account = {'username': 'account', 'password': 'secret'}

	def handle(request):
		requests.append(request)
		assert request.url.path == '/api/user/login'
		assert json.loads(request.content) == account
		assert 'authorization' not in request.headers
		if len(requests) == 1:
			return httpx2.Response(status_code, text='<html>WAF</html>', headers={'Content-Type': 'text/html'})
		return httpx2.Response(200, json={'success': True, 'data': {'access_token': 'jwt-token'}})

	monkeypatch.setattr(checkin.asyncio, 'sleep', AsyncMock())
	monkeypatch.setattr(
		checkin, 'get_all_waf_cookies', AsyncMock(return_value=[{name: 'fresh' for name in checkin.WAF_COOKIE_NAMES}])
	)

	async def exercise():
		async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
			return await checkin.login_anyrouter(client, account, '账号 1')

	assert run_async(exercise())['Authorization'] == 'Bearer jwt-token'
	assert len(requests) == 2


def test_get_all_waf_cookies_limits_acquisition_attempts_and_does_not_cache_failures(monkeypatch):
	get_single = AsyncMock(return_value=None)
	save_cache = MagicMock()
	sleep = AsyncMock()
	playwright = MagicMock()
	launch = AsyncMock()
	playwright.return_value.__aenter__.return_value.chromium.launch = launch
	monkeypatch.setattr(checkin, 'get_single_waf_cookies', get_single)
	monkeypatch.setattr(checkin, 'save_waf_cache', save_cache)
	monkeypatch.setattr(checkin, 'async_playwright', playwright)
	monkeypatch.setattr(checkin.asyncio, 'sleep', sleep)
	assert run_async(checkin.get_all_waf_cookies(2, force_refresh=True)) == [None, None]
	assert get_single.await_count == checkin.MAX_RETRIES
	assert [call.args[0] for call in sleep.await_args_list] == [1.0, 2.0]
	save_cache.assert_not_called()
	launch.return_value.close.assert_awaited_once()


def test_anyrouter_waf_refresh_is_isolated_between_concurrent_accounts(monkeypatch):
	monkeypatch.setattr(
		checkin, 'get_all_waf_cookies', AsyncMock(return_value=[{name: 'fresh' for name in checkin.WAF_COOKIE_NAMES}])
	)
	monkeypatch.setattr(checkin.asyncio, 'sleep', AsyncMock())
	request_counts = defaultdict(int)

	def handle(request):
		identity = request.headers['Authorization'].removeprefix('Bearer ')
		request_counts[identity] += 1
		assert f'session=session-{identity}' in request.headers['cookie']
		if identity == '1' and request_counts[identity] == 1:
			return httpx2.Response(200, text='<html>WAF</html>', headers={'Content-Type': 'text/html'})
		return httpx2.Response(200, json={'success': True})

	async def exercise():
		transport = httpx2.MockTransport(handle)
		async with (
			httpx2.AsyncClient(transport=transport, cookies={'session': 'session-1', 'acw_tc': 'old-1'}) as first,
			httpx2.AsyncClient(transport=transport, cookies={'session': 'session-2', 'acw_tc': 'old-2'}) as second,
		):
			await asyncio.gather(
				checkin.request_anyrouter(first, 'GET', '/api/user/self', checkin.build_headers('1'), '账号 1'),
				checkin.request_anyrouter(second, 'GET', '/api/user/self', checkin.build_headers('2'), '账号 2'),
			)
			assert first.cookies['acw_tc'] == 'fresh'
			assert second.cookies['acw_tc'] == 'old-2'
			assert first.cookies['session'] == 'session-1'
			assert second.cookies['session'] == 'session-2'

	run_async(exercise())
	assert dict(request_counts) == {'1': 2, '2': 1}


def test_verify_agentrouter_checkin_log_requires_new_log_after_login():
	class FakePage:
		def __init__(self, items):
			self.items = items
			self.calls = []

		async def evaluate(self, script, payload):
			self.calls.append(payload)
			return {
				'status': 200,
				'content_type': 'application/json',
				'text': json.dumps({'success': True, 'data': {'items': self.items}}, ensure_ascii=False),
				'url': f'https://agentrouter.org{payload["endpoint"]}',
			}

	page = FakePage([{'created_at': 200, 'type': 4, 'content': '每日签到成功，增加额度 ＄25.000000 额度'}])
	status, content = run_async(checkin.verify_agentrouter_checkin_log(page, 190, 'Agent 主账号', 38150, {}))

	assert status == 'success'
	assert '每日签到成功' in content
	assert 'type=4' in page.calls[0]['endpoint']
	assert page.calls[0]['headers'] == {'New-Api-User': '38150'}


def test_get_agentrouter_user_info_sends_user_header():
	class FakePage:
		def __init__(self):
			self.calls = []

		async def evaluate(self, script, payload):
			self.calls.append(payload)
			return {
				'status': 200,
				'content_type': 'application/json',
				'text': json.dumps({'success': True, 'data': {'quota': 500000, 'used_quota': 0}}),
				'url': f'https://agentrouter.org{payload["endpoint"]}',
			}

	page = FakePage()
	balance, info = run_async(checkin.get_agentrouter_user_info(page, 'Agent 主账号', 38150, {}))

	assert balance == {'quota': 1.0, 'used_quota': 0.0}
	assert info == '余额: $1.0, 已用: $0.0'
	assert page.calls[0]['headers'] == {'New-Api-User': '38150'}


def test_verify_agentrouter_checkin_log_marks_earlier_log_as_skipped(monkeypatch):
	class FakePage:
		async def evaluate(self, script, payload):
			return {
				'status': 200,
				'content_type': 'application/json',
				'text': json.dumps(
					{
						'success': True,
						'data': {
							'items': [
								{'created_at': 100, 'type': 4, 'content': '每日签到成功，增加额度 ＄25.000000 额度'}
							]
						},
					},
					ensure_ascii=False,
				),
				'url': f'https://agentrouter.org{payload["endpoint"]}',
			}

	async def no_sleep(_delay):
		return None

	monkeypatch.setattr(checkin.asyncio, 'sleep', no_sleep)
	status, _ = run_async(checkin.verify_agentrouter_checkin_log(FakePage(), 190, 'Agent 主账号', 38150, {}))

	assert status == 'skipped'


def test_agentrouter_login_uses_latest_local_or_server_timestamp():
	assert checkin.get_agentrouter_login_reference_time(200, 100) == 200
	assert checkin.get_agentrouter_login_reference_time(200, 210) == 210
	assert checkin.get_agentrouter_login_reference_time(200, 'invalid') == 200


def test_agentrouter_browser_fetch_sets_browser_timeout():
	class FakePage:
		def __init__(self):
			self.script = ''
			self.payload = {}

		async def evaluate(self, script, payload):
			self.script = script
			self.payload = payload
			return {
				'status': 200,
				'content_type': 'application/json',
				'text': '{}',
				'url': 'https://agentrouter.org/api/status',
			}

	page = FakePage()
	response = run_async(checkin.agentrouter_browser_fetch(page, '/api/status'))

	assert response['status'] == 200
	assert page.payload['timeout_ms'] == checkin.AGENTROUTER_FETCH_TIMEOUT_MS
	assert 'AbortController' in page.script
	assert 'clearTimeout(timeoutId)' in page.script


def test_agentrouter_browser_fetch_retries_python_timeout(monkeypatch):
	class FakePage:
		def __init__(self):
			self.calls = 0

		async def evaluate(self, _script, _payload):
			self.calls += 1
			await asyncio.get_running_loop().create_future()

	page = FakePage()
	monkeypatch.setattr(checkin, 'AGENTROUTER_FETCH_TIMEOUT_MS', 1)
	monkeypatch.setattr(checkin, 'AGENTROUTER_FETCH_TIMEOUT_GRACE', 0.001)
	monkeypatch.setattr(checkin, 'RETRY_BASE_DELAY', 0)

	with pytest.raises(RuntimeError, match=r'AgentRouter 请求超时: /api/status'):
		run_async(checkin.agentrouter_browser_fetch(page, '/api/status'))

	assert page.calls == checkin.MAX_RETRIES


def test_main_combines_both_providers_and_respects_notify_policy():
	captured: dict[str, Any] = {}

	async def fake_run_anyrouter_checkins(accounts):
		assert accounts[0]['username'] == 'user-1'
		return [
			{
				'success': True,
				'account_index': 0,
				'user_info': '余额: $11.0, 已用: $0.0',
				'error': None,
				'balance_before': {'quota': 10.0, 'used_quota': 0.0},
				'balance_after': {'quota': 11.0, 'used_quota': 0.0},
				'provider': 'AnyRouter',
				'account_name': 'Any 主账号',
			}
		]

	async def fake_run_agentrouter_checkins(accounts):
		assert accounts[0]['email'] == 'user@example.com'
		return [
			{
				'success': False,
				'account_index': 0,
				'user_info': '系统日志: 今日已有签到记录',
				'error': '今日已签到',
				'balance_before': None,
				'balance_after': {'quota': 832.65, 'used_quota': 4717.59},
				'provider': 'AgentRouter',
				'account_name': 'Agent 主账号',
			}
		]

	def fake_build_plain_text_notification(results, success_count, skipped_count, waiting_count, total_count):
		captured['results'] = results
		captured['success_count'] = success_count
		captured['skipped_count'] = skipped_count
		captured['waiting_count'] = waiting_count
		captured['total_count'] = total_count
		return 'plain-text-ok'

	with (
		patch(
			'checkin.load_accounts',
			return_value=[{'name': 'Any 主账号', 'username': 'user-1', 'password': 'secret'}],
		),
		patch(
			'checkin.load_agentrouter_accounts',
			return_value=[{'name': 'Agent 主账号', 'email': 'user@example.com', 'password': 'secret'}],
		),
		patch('checkin.get_beijing_time', return_value='2026-03-29 00:00:00'),
		patch('checkin.run_anyrouter_checkins', fake_run_anyrouter_checkins),
		patch('checkin.run_agentrouter_checkins', fake_run_agentrouter_checkins),
		patch('checkin.build_html_notification') as mock_build_html,
		patch('checkin.build_plain_text_notification', side_effect=fake_build_plain_text_notification),
		patch('checkin.load_notification_state', return_value={'date': '2026-03-29', 'notified_successes': []}),
		patch('checkin.save_notification_state'),
		patch.object(checkin.notify, 'notify_once_enabled', return_value=False),
		patch.object(checkin.notify, 'should_send_checkin', return_value=False) as mock_should_send,
		patch.object(checkin.notify, 'push_message') as mock_push_message,
		patch('checkin.sys.exit') as mock_exit,
	):
		run_async(checkin.main())

	assert captured['success_count'] == 1
	assert captured['skipped_count'] == 1
	assert captured['waiting_count'] == 0
	assert captured['total_count'] == 2
	assert captured['results'][0]['provider'] == 'AnyRouter'
	assert captured['results'][1]['provider'] == 'AgentRouter'
	mock_should_send.assert_called_once_with(1, 1, 2)
	mock_build_html.assert_not_called()
	mock_push_message.assert_not_called()
	mock_exit.assert_called_once_with(0)


def test_build_plain_text_notification_highlights_status_stats_and_details():
	with patch('checkin.get_beijing_time', return_value='2026-03-30 09:54:49'):
		text = checkin.build_plain_text_notification(
			[
				{
					'success': True,
					'account_index': 0,
					'user_info': '余额: $2992.75, 已用: $207.25',
					'error': None,
					'balance_before': {'quota': 2967.75, 'used_quota': 207.25},
					'balance_after': {'quota': 2992.75, 'used_quota': 207.25},
				}
			],
			success_count=1,
			skipped_count=0,
			waiting_count=0,
			total_count=1,
		)

	assert text == '\n'.join(
		[
			'全部账号签到成功',
			'时间：2026-03-30 09:54:49（北京时间）',
			'',
			'统计：',
			'- 成功：1/1',
			'- 已签：0/1',
			'- 等待：0/1',
			'- 失败：0/1',
			'',
			'明细：',
			'1) [AnyRouter] 账号 1｜[成功]',
			'   奖励：+$25.0',
			'   余额：$2992.75｜已用：$207.25',
		]
	)


def test_build_html_notification_uses_glass_fallback_and_responsive_layout():
	with patch('checkin.get_beijing_time', return_value='2026-08-21 02:00:00'):
		html = checkin.build_html_notification(
			[
				checkin.make_result(
					success=False,
					account_index=0,
					provider='AgentRouter',
					account_name='Agent 主账号',
					error='今日已签到',
				),
			],
			success_count=0,
			skipped_count=1,
			waiting_count=0,
			total_count=1,
		)

	assert 'background-image: radial-gradient' in html
	assert 'background: #f8fafc; background: rgba(255,255,255,.68)' in html
	assert 'backdrop-filter: blur(20px) saturate(1.45)' in html
	assert 'box-shadow: 0 24px 60px rgba(15,23,42,.12)' in html
	assert '@media only screen and (max-width: 560px)' in html
	assert 'class="stat-cell"' in html
	assert 'AgentRouter' in html
	assert '今日已签' in html


def test_notify_once_preserves_skipped_then_hides_previously_successful_provider():
	agent_success = checkin.make_result(
		success=True,
		account_index=0,
		provider='AgentRouter',
		account_name='Agent 主账号',
		account_key='agent-key',
	)
	any_skipped = checkin.make_result(
		success=False,
		account_index=0,
		provider='AnyRouter',
		account_name='Any 主账号',
		account_key='any-key',
		error='今日已签到',
	)

	first_results, first_successes = checkin.build_notification_results(
		[agent_success, any_skipped],
		{'date': '2026-08-21', 'notified_successes': []},
		notify_once=True,
	)

	assert [checkin.get_result_status(result) for result in first_results] == ['success', 'skipped']
	assert first_successes == ['agent-key']
	assert checkin.build_notification_title(first_results) == 'AgentRouter 签到成功'

	any_success = checkin.make_result(
		success=True,
		account_index=0,
		provider='AnyRouter',
		account_name='Any 主账号',
		account_key='any-key',
	)
	agent_skipped = checkin.make_result(
		success=False,
		account_index=0,
		provider='AgentRouter',
		account_name='Agent 主账号',
		account_key='agent-key',
		error='今日已签到',
	)

	second_results, second_successes = checkin.build_notification_results(
		[agent_skipped, any_success],
		{'date': '2026-08-21', 'notified_successes': ['agent-key']},
		notify_once=True,
	)

	assert len(second_results) == 1
	assert not isinstance(second_results[0], BaseException)
	assert second_results[0].get('provider') == 'AnyRouter'
	assert second_successes == ['any-key']
	assert checkin.build_notification_title(second_results) == 'AnyRouter 签到成功'


def test_run_exit_code_fails_only_when_failures_exist_without_new_success():
	assert checkin.get_run_exit_code(success_count=0, fail_count=1) == 1
	assert checkin.get_run_exit_code(success_count=1, fail_count=1) == 0
	assert checkin.get_run_exit_code(success_count=0, fail_count=0) == 0


def assert_dotenv_accounts_are_loadable(env_path: Path) -> set[str]:
	"""断言一个 .env 片段能被 dotenv 解析，且账号 JSON 可被 checkin 正常读取。"""
	values = dotenv_values(env_path)
	found: set[str] = set()
	for key, required_fields in REQUIRED_ACCOUNT_FIELDS.items():
		raw = values.get(key)
		if raw is None:
			continue
		found.add(key)
		accounts = json.loads(raw)
		assert isinstance(accounts, list) and accounts, f'{key} 必须是非空 JSON 数组'
		for account in accounts:
			missing = [field for field in required_fields if not account.get(field)]
			assert not missing, f'{key} 缺少必需字段: {missing}'

	unexpected = {key for key in values if key not in REQUIRED_ACCOUNT_FIELDS and not key.isidentifier()}
	assert not unexpected, f'dotenv 解析出非法键名，说明存在跨行裸值: {sorted(unexpected)}'
	return found


def test_env_example_accounts_are_parsable():
	found = assert_dotenv_accounts_are_loadable(project_root / '.env.example')
	assert found == set(REQUIRED_ACCOUNT_FIELDS)


def test_readme_env_snippets_are_parsable(tmp_path: Path):
	readme = (project_root / 'README.md').read_text(encoding='utf-8')
	blocks = [block for block in re.findall(r'```bash\n(.*?)```', readme, re.DOTALL) if '_ACCOUNTS=' in block]
	assert blocks, 'README 中缺少 .env 账号配置示例'

	for index, block in enumerate(blocks):
		env_path = tmp_path / f'readme_{index}.env'
		env_path.write_text(block, encoding='utf-8')
		assert assert_dotenv_accounts_are_loadable(env_path), f'README 第 {index + 1} 段示例未解析出账号配置'


def test_run_agentrouter_checkins_survives_unexpected_account_exception(monkeypatch):
	"""即使账号级处理函数意外抛出，批次也必须逐账号降级而不是整批抛出。"""

	async def exploding_checkin(browser, account, index):
		if index == 0:
			raise RuntimeError('unexpected internal failure')
		return checkin.make_result(
			success=True,
			account_index=index,
			provider='AgentRouter',
			account_name=checkin.get_agentrouter_account_name(account, index),
		)

	monkeypatch.setattr(checkin, 'check_in_agentrouter_account', exploding_checkin)

	accounts: list[Any] = [
		{'email': 'boom@example.com', 'password': 'p'},
		{'email': 'fine@example.com', 'password': 'p'},
	]

	results: list[Any] = run_async(checkin.run_agentrouter_checkins(accounts))

	assert len(results) == 2
	assert results[0]['success'] is False
	assert '处理异常' in (results[0]['error'] or '')
	assert results[0]['account_name'] == 'bo***@example.com'
	assert results[1]['success'] is True


def test_agentrouter_account_name_tolerates_non_string_name():
	"""name 写成非字符串时不得抛异常，回退到脱敏邮箱。"""
	get_name = checkin.get_agentrouter_account_name
	assert get_name(cast(Any, {'name': 123, 'email': 'user@example.com'}), 0) == 'us***@example.com'
	assert get_name(cast(Any, {'name': None, 'email': 'ab@example.com'}), 0) == 'a***@example.com'
	assert get_name(cast(Any, {'name': '  ', 'email': 'bad-email'}), 3) == '账号 4'
	assert get_name(cast(Any, {'name': '  主力号  ', 'email': 'x@y.z'}), 0) == '主力号'


def test_mask_email_never_leaks_full_address():
	assert checkin.mask_email('someone@example.com') == 'so***@example.com'
	assert checkin.mask_email('ab@example.com') == 'a***@example.com'
	assert checkin.mask_email('no-at-sign') == ''
	assert checkin.mask_email(None) == ''
