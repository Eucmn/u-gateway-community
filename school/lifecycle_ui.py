"""单校后台的生命周期提示/锁定层。续期按钮复用页面已有的 rw2 弹窗。"""

CSS = '''
<style id="lifecycle-css">
.lifecycle-bar{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);z-index:9000;display:flex;align-items:center;gap:12px;max-width:calc(100vw - 32px);padding:10px 14px;border:1px solid #efd58b;border-radius:12px;background:#fff9df;color:#5c4a12;box-shadow:0 10px 30px rgba(60,48,8,.16);font-size:12.5px;line-height:1.5}
.lifecycle-bar button{border:0;border-radius:9px;background:#e5b91b;color:#2f2708;font:inherit;font-weight:700;padding:8px 14px;cursor:pointer;white-space:nowrap}
.lifecycle-bar button:hover{background:#d8aa0c}
.lifecycle-lock{position:fixed;inset:0;z-index:9000;display:flex;align-items:center;justify-content:center;padding:20px;background:rgba(30,36,30,.48)}
.lifecycle-lock-card{width:min(430px,100%);background:#fff;border:1px solid #e6e9dd;border-radius:16px;padding:26px 30px 24px;text-align:center;box-shadow:0 24px 70px rgba(20,26,20,.28)}
.lifecycle-lock-card h2{margin:0 0 8px;font-size:19px;font-weight:700;color:#242824}
.lifecycle-lock-card p{margin:0 0 18px;font-size:13px;line-height:1.7;color:#6b7365}
.lifecycle-lock-card button{width:100%;border:0;border-radius:10px;background:#5c8f3f;color:#fff;font:inherit;font-size:14px;font-weight:700;padding:11px 16px;cursor:pointer}
.lifecycle-lock-card button:hover{background:#4f7f35}
html[data-lifecycle-lock="1"] main,html[data-lifecycle-lock="1"] aside{filter:blur(2px);pointer-events:none;user-select:none}
@media(max-width:600px){.lifecycle-bar{bottom:10px;font-size:12px;padding:9px 12px}.lifecycle-lock-card{padding:22px 20px}}
</style>
'''


def render(life):
    state = str((life or {}).get('state') or '')
    if state == 'locked':
        return CSS + (
            '<div class="lifecycle-lock" id="lifecycle-lock">'
            '<div class="lifecycle-lock-card">'
            '<h2>工具服务已锁定</h2>'
            '<p>工具服务已停机超过 7 天，业务功能已暂停。续期成功后立即恢复全部功能。</p>'
            '<button type="button" data-renew>立即续期</button>'
            '</div></div>'
            '<script>document.documentElement.setAttribute("data-lifecycle-lock","1");</script>'
        )
    if (life or {}).get('trial_expired'):
        return CSS + (
            '<div class="lifecycle-bar" id="lifecycle-bar">'
            '<span>三天体验已结束。你仍可查看历史记录和用量。</span>'
            '<button type="button" data-renew>立即续期</button></div>'
        )
    if state == 'stopped':
        return CSS + (
            '<div class="lifecycle-bar" id="lifecycle-bar">'
            '<span>工具服务已停用，自动任务已停止；7 天内续期可立即恢复。</span>'
            '<button type="button" data-renew>立即续期</button>'
            '</div>'
        )
    if state == 'expired_credit':
        return CSS + (
            '<div class="lifecycle-bar" id="lifecycle-bar">'
            '<span>工具服务已到期，正在消耗剩余平台额度；模型额度充值已暂停，请尽快续期。</span>'
            '<button type="button" data-renew>立即续期</button>'
            '</div>'
        )
    return ''
