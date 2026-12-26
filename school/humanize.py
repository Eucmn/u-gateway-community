"""判断一段中文像不像真人在社交平台随手发的帖子。

纯规则、不调模型、不联网，可离线单测。
用途：生成草稿入库前的最后一道闸。分数不够就 rejected，不进待审核队列。
红线（用户 2026-10-31 定）：不像真人，不许生成、不许发布。
"""
import re

# 一眼 AI 的句式。权重高：出现即重扣。
AI_PATTERNS = [
    (r'你会怎么', 16), (r'大家会怎么', 18), (r'想听听', 14), (r'各位', 10),
    (r'如何(看待|处理|应对|平衡)', 16), (r'怎么(看待|处理|应对|平衡|取舍)', 14),
    (r'什么(看法|想法|体验)', 12), (r'有没有(人|小伙伴|同款)', 10),
    (r'不妨', 12), (r'或许', 8), (r'某种程度上', 14), (r'说到底', 12),
    (r'归根结底', 14), (r'本质上', 12), (r'值得(我们|思考|注意)', 12),
    (r'意味着', 8), (r'一方面', 12), (r'另一方面', 12),
    (r'不仅.{0,12}而且', 14), (r'从而', 10), (r'此外', 10), (r'然而', 8),
    (r'因此', 8), (r'综上', 16), (r'首先.{0,40}其次', 16),
    (r'既.{1,10}又', 10), (r'是.{1,8}，还是.{1,8}，还是', 14),
    (r'别急着', 10), (r'允许.{0,6}待一会', 12), (r'推向行动', 12),
]
# 真人也会用、但 AI 用得过密的词。权重低。
SOFT_WORDS = [('其实', 5), ('往往', 6), ('真正', 5), ('所谓', 6), ('一定程度', 10)]

# 口语/网感标记，加分项。真人随手发帖常带。
COLLOQUIAL = ['啊', '吧', '呗', '哈', '诶', '唉', '哎', '靠', '草', '麻了', '服了',
              '谁懂', '绝了', '笑死', '无语', '确实', '真的', '就', '咋', '啥', '俺',
              'emm', 'emmm', 'xd', 'hhh', '233', '救命', '顶不住', '绷不住']


def _sentences(text):
    # 真人在社交平台常用空格代替标点断句，空格也要算断句点
    parts = [p for p in re.split(r'[。！？!?\n；;]+|\s+', text) if p.strip()]
    return parts or [text]


def check(text):
    """返回 {'score':0-100, 'ok':bool, 'flags':[命中原因]}。"""
    t = (text or '').strip()
    flags = []
    score = 78.0
    if not t:
        return {'score': 0, 'ok': False, 'flags': ['正文为空']}

    low = t.lower()
    # 1) AI 句式
    hit_ai = 0
    for pat, w in AI_PATTERNS:
        if re.search(pat, t):
            hit_ai += 1
            score -= w
            flags.append('AI句式:' + pat)
            if hit_ai >= 3:
                break
    soft = sum(wt for w, wt in SOFT_WORDS if w in t)
    if soft:
        score -= soft
        flags.append('书面高频词')

    # 2) 问句密度：真人发帖少用问号收尾，更不会整条都在问
    q = t.count('？') + t.count('?')
    sents = _sentences(t)
    if q >= 2:
        score -= 22
        flags.append(f'问号{q}个，像采访')
    elif q == 1 and len(sents) <= 2:
        score -= 14
        flags.append('通篇一个问句')
    if t.rstrip().endswith(('？', '?')):
        score -= 12
        flags.append('以问句结尾')
    if re.match(r'^(你会|大家|有人|是不是|要不要|如何|怎么|什么|为什么|能不能|该不该)', t):
        score -= 12
        flags.append('疑问词开头')

    # 3) 句子长度：真人短，书面长
    avg = sum(len(s) for s in sents) / len(sents)
    if avg > 32:
        score -= 16
        flags.append(f'平均句长{avg:.0f}字，书面腔')
    elif avg > 24:
        score -= 8
        flags.append(f'平均句长{avg:.0f}字偏长')

    # 4) 过于工整：每句都完整、并列三连、分号破折号
    if len(sents) >= 3 and all(len(s) >= 12 for s in sents):
        score -= 10
        flags.append('每句都完整，太工整')
    if len(re.findall(r'、', t)) >= 3:
        score -= 8
        flags.append('三连顿号罗列')
    if '；' in t or '——' in t or '—' in t:
        score -= 6
        flags.append('分号/破折号')

    # 5) 长度：平台随手帖多在 15-80 字
    if len(t) > 130:
        score -= 12
        flags.append(f'正文{len(t)}字偏长')
    elif len(t) < 8:
        score -= 10
        flags.append('过短')

    # 6) 口语加分
    col = sum(1 for w in COLLOQUIAL if w in low)
    if col:
        score += min(col * 6, 18)
    # 不打句号更像随手发
    if not t.rstrip().endswith(('。', '！', '!', '？', '?')):
        score += 5
    # 第一人称具体化
    if re.search(r'我(们)?(的|在|今天|昨天|刚|室友|舍友|宿舍|班|课)', t):
        score += 6

    score = max(0, min(100, round(score)))
    return {'score': score, 'ok': score >= 68, 'flags': flags}


THRESHOLD = 68
