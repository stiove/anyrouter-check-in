import os
import re
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import unescape
from typing import Callable, Literal

import httpx2

# 通知超时配置
NOTIFY_TIMEOUT = 30.0


def _response_payload(response: httpx2.Response) -> dict[str, object] | str | None:
	"""读取通知接口响应；无法解析时保留纯文本内容。"""
	try:
		payload = response.json()
	except ValueError:
		return response.text.strip()
	return payload if isinstance(payload, dict) else None


def _require_business_success(response: httpx2.Response, provider: str) -> None:
	"""HTTP 成功不代表业务成功，按各渠道业务码确认投递结果。"""
	response.raise_for_status()
	payload = _response_payload(response)
	if provider == 'DingTalk' or provider == 'WeCom':
		if not isinstance(payload, dict) or payload.get('errcode') != 0:
			raise RuntimeError(f'{provider} 业务响应失败: {str(payload)[:120]}')
	elif provider == 'Feishu':
		if not isinstance(payload, dict) or payload.get('code', payload.get('StatusCode')) != 0:
			raise RuntimeError(f'{provider} 业务响应失败: {str(payload)[:120]}')
	elif provider == 'ServerPush':
		if not isinstance(payload, dict) or payload.get('code') != 0:
			raise RuntimeError(f'{provider} 业务响应失败: {str(payload)[:120]}')
	elif provider == 'Xizhi':
		if isinstance(payload, dict):
			if payload.get('code') not in (0, 200):
				raise RuntimeError(f'{provider} 业务响应失败: {str(payload)[:120]}')
		elif isinstance(payload, str) and payload.lower() != 'success':
			raise RuntimeError(f'{provider} 业务响应失败: {payload[:120]}')
		elif payload is None:
			raise RuntimeError(f'{provider} 业务响应失败: 空响应')


class NotificationKit:
	"""多平台通知工具类"""

	def __init__(self) -> None:
		self.last_email_sent = False
		self.reload_from_env()

	def reload_from_env(self) -> None:
		"""重新读取通知配置，支持 main() 先加载 .env 后再发送。"""
		self.email_user: str = os.getenv('EMAIL_USER', '')
		self.email_pass: str = os.getenv('EMAIL_PASS', '')
		self.email_to: str = os.getenv('EMAIL_TO', '')
		self.xizhi_key: str | None = os.getenv('XIZHI_KEY')
		self.server_push_key: str | None = os.getenv('SERVERPUSHKEY')
		self.dingding_webhook: str | None = os.getenv('DINGDING_WEBHOOK')
		self.feishu_webhook: str | None = os.getenv('FEISHU_WEBHOOK')
		self.weixin_webhook: str | None = os.getenv('WEIXIN_WEBHOOK')

	def email_is_configured(self) -> bool:
		"""邮箱三项配置是否齐全。"""
		return bool(self.email_user and self.email_pass and self.email_to)

	@staticmethod
	def _env_flag(name: str, default: bool = False) -> bool:
		value = os.getenv(name)
		if value is None or not value.strip():
			return default
		return value.strip().lower() in {'1', 'true', 'yes', 'on', 'y'}

	def should_send_checkin(self, success_count: int, skipped_count: int, total_count: int) -> bool:
		"""默认每轮推送；NOTIFY_ONCE=true 时仅推送新成功或失败。"""
		fail_count = max(total_count - success_count - skipped_count, 0)
		if total_count <= 0:
			return False
		if not self.notify_once_enabled():
			return True
		return success_count > 0 or fail_count > 0

	def notify_once_enabled(self) -> bool:
		"""是否启用每日成功通知去重。"""
		return self._env_flag('NOTIFY_ONCE', default=False)

	@staticmethod
	def _html_to_text(content: str) -> str:
		"""将 HTML 内容转为纯文本，用于不支持 HTML 的渠道。"""
		if not content:
			return '(无内容)'

		text = re.sub(r'(?i)<br\s*/?>', '\n', content)
		text = re.sub(r'(?i)</(p|div|h[1-6]|section|tr|table)>', '\n', text)
		text = re.sub(r'(?i)<li[^>]*>', '- ', text)
		text = re.sub(r'(?i)</li>', '\n', text)
		text = re.sub(r'<[^>]+>', '', text)
		text = unescape(text)
		text = re.sub(r'\n{3,}', '\n\n', text).strip()
		return text or '(无内容)'

	def send_email(
		self,
		title: str,
		content: str,
		msg_type: Literal['text', 'html'] = 'text',
		plain_text_content: str | None = None,
	) -> str:
		"""发送邮件通知"""
		if not self.email_user or not self.email_pass or not self.email_to:
			raise ValueError('未配置邮箱信息')

		# 确保内容不为空
		if not content or not content.strip():
			content = '(无内容)'

		msg = MIMEMultipart('alternative')
		msg['From'] = f'Router Assistant <{self.email_user}>'
		msg['To'] = self.email_to
		msg['Subject'] = title

		# 同时添加纯文本和 HTML 版本，确保兼容性
		plain_text = plain_text_content or (self._html_to_text(content) if msg_type == 'html' else content)
		text_part = MIMEText(plain_text, 'plain', 'utf-8')
		msg.attach(text_part)

		# 如果是 HTML 格式，额外添加 HTML 版本
		if msg_type == 'html':
			html_part = MIMEText(content, 'html', 'utf-8')
			msg.attach(html_part)

		smtp_server = f'smtp.{self.email_user.split("@")[1]}'
		server = smtplib.SMTP_SSL(smtp_server, 465, timeout=int(NOTIFY_TIMEOUT))
		try:
			server.login(self.email_user, self.email_pass)
			server.send_message(msg)
		finally:
			try:
				server.quit()
			except Exception:
				# 忽略关闭连接时的异常，邮件已发送成功
				pass
		return msg_type

	def send_xizhi(self, title: str, content: str) -> str:
		"""发送息知通知（仅支持文本）"""
		if not self.xizhi_key:
			raise ValueError('未配置息知 Key')

		data = {'title': title, 'content': content}
		with httpx2.Client(timeout=NOTIFY_TIMEOUT) as client:
			response = client.post(f'https://xizhi.qqoq.net/{self.xizhi_key}.send', json=data)
			_require_business_success(response, 'Xizhi')
		return 'text'

	def send_serverPush(self, title: str, content: str) -> str:
		"""发送 Server酱 通知"""
		if not self.server_push_key:
			raise ValueError('未配置 Server酱 Key')

		data = {'title': title, 'desp': content}
		with httpx2.Client(timeout=NOTIFY_TIMEOUT) as client:
			response = client.post(f'https://sctapi.ftqq.com/{self.server_push_key}.send', json=data)
			_require_business_success(response, 'ServerPush')
		return 'markdown'

	def send_dingtalk(self, title: str, content: str, msg_format: Literal['text', 'markdown'] = 'text') -> str:
		"""发送钉钉机器人通知，按指定格式发送。"""
		if not self.dingding_webhook:
			raise ValueError('未配置钉钉 Webhook')

		if msg_format == 'markdown':
			data = {
				'msgtype': 'markdown',
				'markdown': {'title': title, 'text': f'### {title}\n\n{content}'},
			}
		else:
			data = {'msgtype': 'text', 'text': {'content': f'{title}\n{content}'}}

		with httpx2.Client(timeout=NOTIFY_TIMEOUT) as client:
			response = client.post(self.dingding_webhook, json=data)
			_require_business_success(response, 'DingTalk')
		return msg_format

	def send_feishu(self, title: str, content: str, msg_format: Literal['text', 'markdown'] = 'markdown') -> str:
		"""发送飞书机器人通知，按指定格式发送。"""
		if not self.feishu_webhook:
			raise ValueError('未配置飞书 Webhook')

		if msg_format == 'markdown':
			data = {
				'msg_type': 'interactive',
				'card': {
					'elements': [{'tag': 'markdown', 'content': content, 'text_align': 'left'}],
					'header': {'template': 'blue', 'title': {'content': title, 'tag': 'plain_text'}},
				},
			}
		else:
			data = {'msg_type': 'text', 'content': {'text': f'{title}\n{content}'}}

		with httpx2.Client(timeout=NOTIFY_TIMEOUT) as client:
			response = client.post(self.feishu_webhook, json=data)
			_require_business_success(response, 'Feishu')
		return msg_format

	def send_wecom(self, title: str, content: str, msg_format: Literal['text', 'markdown'] = 'text') -> str:
		"""发送企业微信机器人通知，按指定格式发送。"""
		if not self.weixin_webhook:
			raise ValueError('未配置企业微信 Webhook')

		if msg_format == 'markdown':
			data = {'msgtype': 'markdown', 'markdown': {'content': f'### {title}\n{content}'}}
		else:
			data = {'msgtype': 'text', 'text': {'content': f'{title}\n{content}'}}

		with httpx2.Client(timeout=NOTIFY_TIMEOUT) as client:
			response = client.post(self.weixin_webhook, json=data)
			_require_business_success(response, 'WeCom')
		return msg_format

	def push_message(
		self,
		title: str,
		content: str,
		msg_type: Literal['text', 'html'] = 'text',
		text_content: str | None = None,
	) -> int:
		"""推送消息到所有已配置的通知渠道"""
		self.reload_from_env()
		self.last_email_sent = False
		html_content = content if msg_type == 'html' else content.replace('\n', '<br>')
		plain_text_content = (
			text_content.strip()
			if text_content and text_content.strip()
			else (self._html_to_text(content) if msg_type == 'html' else content)
		)
		markdown_content = plain_text_content

		notifications: list[tuple[str, Callable[[], str]]] = [
			(
				'Email',
				lambda: self.send_email(
					title,
					html_content if msg_type == 'html' else plain_text_content,
					msg_type,
					plain_text_content,
				),
			),
			('Xizhi', lambda: self.send_xizhi(title, plain_text_content)),
			('Server Push', lambda: self.send_serverPush(title, markdown_content)),
			('DingTalk', lambda: self.send_dingtalk(title, plain_text_content, 'text')),
			('Feishu', lambda: self.send_feishu(title, markdown_content, 'markdown')),
			('WeChat Work', lambda: self.send_wecom(title, plain_text_content, 'text')),
		]

		success_count = 0
		for name, func in notifications:
			try:
				used_format = func()
				if name == 'Email':
					self.last_email_sent = True
				print(f'[{name}]: 消息推送成功 (格式: {used_format})')
				success_count += 1
			except ValueError as e:
				# 配置缺失，静默跳过
				print(f'[{name}]: 跳过 - {e}')
			except httpx2.HTTPStatusError as e:
				print(f'[{name}]: HTTP 错误 - {e.response.status_code}')
			except httpx2.TimeoutException:
				print(f'[{name}]: 请求超时')
			except Exception as e:
				print(f'[{name}]: 失败 - {str(e)[:50]}')

		print(f'[通知] 共 {success_count} 个通知发送成功')
		return success_count


notify = NotificationKit()
