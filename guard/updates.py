"""Manual, read-only GitHub release checks. Only a validated tag enters the UI."""
from dataclasses import dataclass
import json
import re

from .common import VERSION, OperationCancelled, check_cancelled, run


REPOSITORY = 'Pkaijie/v2rayn_split_guard'
LATEST_API = f'https://api.github.com/repos/{REPOSITORY}/releases/latest'
RELEASES_URL = f'https://github.com/{REPOSITORY}/releases'
PART = r'(0|[1-9][0-9]{0,8})'
VERSION_PATTERN = re.compile(rf'[vV]?{PART}\.{PART}\.{PART}')


@dataclass(frozen=True)
class UpdateResult:
    title: str
    message: str
    tag: str = ''

    @property
    def url(self):
        # Never follow a URL supplied in the release body or asset metadata.
        if VERSION_PATTERN.fullmatch(self.tag):
            return f'{RELEASES_URL}/tag/{self.tag}'
        return RELEASES_URL


def _failure(message):
    return UpdateResult('未能检查更新', message)


def _version(tag):
    match = VERSION_PATTERN.fullmatch(tag) if isinstance(tag, str) else None
    return tuple(map(int, match.groups())) if match else None


def _parse_response(response):
    body, separator, status = response.rpartition('\n')
    if not separator or not re.fullmatch(r'[0-9]{3}', status):
        return _failure('无法识别 GitHub 响应，请稍后重试。')
    if status == '404':
        return _failure('未找到公开的正式版，请前往发布页确认。')
    if status in ('403', '429'):
        return _failure('GitHub 限制了本次请求，请稍后重试或直接查看发布页。')
    if status != '200':
        return _failure(f'GitHub 请求失败（HTTP {status}），请稍后重试。')

    try:
        release = json.loads(body)
    except (ValueError, RecursionError):
        return _failure('无法解析 GitHub 响应，请检查网络后重试。')
    if (not isinstance(release, dict) or release.get('draft') is not False
            or release.get('prerelease') is not False):
        return _failure('未获取到有效的正式版信息，请前往发布页确认。')
    tag = release.get('tag_name')
    latest, local = _version(tag), _version(VERSION)
    if not latest or not local:
        return _failure('无法识别版本号，请前往发布页核对。')
    if latest > local:
        return UpdateResult('发现新版本', '可在 GitHub 发布页查看更新说明并手动下载新版。', tag)
    if latest < local:
        return UpdateResult('当前版本高于最新正式版', '当前版本比 GitHub 上的正式版更新，无需降级。', tag)
    return UpdateResult('已是最新版本', '当前版本与 GitHub 上的最新正式版一致。', tag)


def check_for_updates(stop=None, progress=None):
    check_cancelled(stop)
    if progress:
        progress('正在查询 GitHub 最新正式版')
    try:
        response = run([
            'curl.exe', '-q', '--silent', '--show-error', '--proto', '=https',
            '--connect-timeout', '5', '--max-time', '12', '--max-filesize', '1048576',
            '--user-agent', 'V2rayNSplitGuard', '--header', 'Accept: application/vnd.github+json',
            '--write-out', '\n%{http_code}', LATEST_API,
        ], 15, stop)
    except OperationCancelled:
        raise
    except (RuntimeError, OSError) as error:
        # curl errors may include local paths, proxy details or remote content.
        check_cancelled(stop)
        code = getattr(error, 'returncode', None)
        if code == 28 or isinstance(error, TimeoutError):
            return _failure('连接 GitHub 超时，请检查网络后重试。')
        if code in (35, 60):
            return _failure('无法建立安全的 HTTPS 连接，请检查系统时间和证书。')
        if code == 63:
            return _failure('GitHub 响应过大，请直接查看发布页。')
        if isinstance(error, OSError):
            return _failure('无法启动系统 curl，请直接查看发布页。')
        return _failure('无法连接 GitHub，请检查网络后重试。')
    check_cancelled(stop)
    return _parse_response(response)
