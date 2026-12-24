"""
Live2D 离屏渲染
"""
import os, time, json, math, threading, sys, random, gc, logging
import numpy as np
from PIL import Image
import pygame
from pygame.locals import *
from OpenGL.GL import *
import live2d.v3 as live2d

# 渲染线程的异常走标准日志：Dafeiyu.py 里 basicConfig 配的是根 logger，
# 所以这里的记录会一并落进 userdata/dafeiyu.log（打包版没有控制台，print 等于扔掉）
log = logging.getLogger("live2d_renderer")


def _get_base_dir():
    try:
        return sys._MEIPASS
    except AttributeError:
        return os.path.dirname(os.path.abspath(__file__))

MODEL_ROOT = os.path.join(_get_base_dir(), 'live2d_viewer')

# ---------------------------------------------------------------------------
# 形象（形态）表：一只桌宠可以挂多套 Live2D 形象，切换时整个渲染器按新形态重建。
#   dir/json    形态目录与 model3.json（相对 live2d_viewer）
#   fit_*       构图（SetScale/SetOffset，实测）：fit_scale/fit_offset_y 管大小与上下，
#               fit_offset_x 管左右（默认 0 = 模型自己的横向位置；偏了才填，单位=画布宽的一半）
#   normal_face 该形态的"日常脸"：None = 用模型自己的默认值（无动作素材的形态就属于这种）
#   aliases     参数别名：模型里的参数不叫 ParamXxx 时映射到我们的规范名。
#               **不配就会静默失效**（眨眼/表情/常态脸还原全都不生效，且不报错）
#   has_motions 有没有动作素材。没有就把 StartMotion 系列变成空操作，行为全靠每帧写参数
#   click_react 点击时来一下程序化的甩头（made-up 反应，代替本该有的触摸动作；两套新形态已改用下面那个）
#   click_exprs 点击时随机播一个表情（按住 CLICK_EXPR_HOLD 秒后自动回到 normal）
#   always_on   每帧固定写的参数（例：中肥鱼启动时套上"水印消除"）
#   has_costumes 有没有装扮配件（按形态：鲸鱼娘 8 槽；小肥鱼 1 槽＝钢盆）
FORMS = {
    'whale': {
        'label': 'Q版肥鱼',
        'dir': 'model', 'json': 'c_0120.model3.json',
        'fit_scale': 1.277, 'fit_offset_y': -0.053, 'fit_offset_x': 0.0,
        'normal_face': {'ParamEyeLOpen': 1.0, 'ParamEyeROpen': 1.0, 'ParamMouthForm': -0.5},
        'aliases': {}, 'has_motions': True, 'click_react': False,
        'always_on': {}, 'has_costumes': True,
        # 情绪 → 表情池（whale 用下面那套默认，见 EMOTION_POOLS）
        'emotion_pools': None, 'eye_owning': None, 'sleep_expr': 'drool',
    },
    'medium': {
        'label': '小女孩肥鱼',
        'dir': os.path.join('forms', 'medium'), 'json': 'medium.model3.json',
        # 构图在真实角色区（char_size × char_size*0.8）上重新标定：内容占区高 93%、上下居中、四边留 9px
        'fit_scale': 1.0145, 'fit_offset_y': -0.0379, 'fit_offset_x': 0.0,
        'normal_face': None,          # 没有动作素材 → 模型默认值就是日常状态
        'aliases': {}, 'has_motions': False, 'click_react': True,
        # 点击反应：随机挑一个表情播（用户拍板：》《眼 / O O 眼 / 脸红）+ 一次小幅甩头保底
        'click_exprs': ['eyes_guillemet', 'eyes_oo', 'blush'],
        # 403 个像素的差：中肥鱼默认带一个小水印，启动就把它消掉（实测 Paramcol_3=1 只改这一小块）
        'always_on': {'Paramcol_3': 1.0}, 'has_costumes': False,
        # 她这 15 个表情是"开关型"（改口型/眼型/部件），按名字对应到情绪上；
        # 尾巴消失/耳朵消失/水印消除 不参与情绪（水印那件在 always_on 里常开）
        # 实测（多帧平均比画面）：**能看出效果的是眼型/脸**——eyes_guillemet(》《)、eyes_oo(O O)、
        # eyes_xx(X X)、face_dark(脸黑)、blush(脸红，较淡)、drool(流口水，很淡)；
        # 而 mouth_switch/mouth_3/teeth/mouth_o/mouth_worry/mouth_chestnut 这几个是"口型开关"，
        # 静止闭嘴时几乎看不出变化（它们本来就是说话时换嘴型用的）⇒ 不参与情绪。
        'emotion_pools': {
            'happy':     ['teeth'],          # 用户拍板：happy 用"龇牙"
            'relaxed':   ['eyes_guillemet'],
            'shy':       ['blush'],
            'surprised': ['eyes_oo', 'eyes_xx'],
            'worried':   ['face_dark'],
            'hurried':   ['eyes_xx'],
            'angry':     ['face_dark'],
            'sleep':     ['drool'],
        },
        'eye_owning': [],          # 这几个是眼型开关，眨眼照常（关掉反而会不眨眼）
        'sleep_expr': 'drool',
    },
    'adult': {
        'label': '成熟女性肥鱼',
        'dir': os.path.join('forms', 'adult'), 'json': 'adult.model3.json',
        'fit_scale': 1.1581, 'fit_offset_y': -0.1439,
        # 水平构图：这套模型的人体在画布里偏左（上半身质心比区域中心左 17px），右移对齐
        'fit_offset_x': 0.1516,
        'normal_face': None,
        # 这套模型的脸参数**没有 Param 前缀**，必须映射，否则眨眼/表情/常态脸还原全部静默失效
        'aliases': {'ParamEyeLOpen': 'EyeLOpen', 'ParamEyeROpen': 'EyeROpen',
                    'ParamEyeBallX': 'EyeBallX', 'ParamEyeBallY': 'EyeBallY',
                    'ParamBrowLY': 'BrowLY', 'ParamBrowRY': 'BrowRY',
                    'ParamBrowLForm': 'BrowLForm', 'ParamBrowRForm': 'BrowRForm',
                    'ParamBodyAngleX': 'BodyAngleX', 'ParamBodyAngleY': 'BodyAngleY'},
        'has_motions': False, 'click_react': True,
        # 点击反应：随机挑一个表情播（用户拍板：三个都随机；"大小变"暂时不用）+ 一次小幅甩头保底
        'click_exprs': ['cry', 'angry', 'blush'],
        'always_on': {},
        'has_costumes': True,          # 只有一个「大小变」槽（size_change 表情写 Size=1） 'has_costumes': False,
        # 这套只有 4 个表情（哭哭/生气/脸红/大小变），能对上的就对上，对不上的情绪不挂表情
        'emotion_pools': {
            'happy':     ['blush'],
            'relaxed':   [],
            'shy':       ['blush'],
            'surprised': [],
            'worried':   ['cry'],
            'hurried':   [],
            'angry':     ['angry'],
            'sleep':     [],       # 没有"闭眼口水"那种表情，睡眠靠每帧强制闭眼
        },
        'eye_owning': [],
        'sleep_expr': None,
    },
    'small': {
        'label': '幼稚小肥鱼',
        'dir': os.path.join('forms', 'small'), 'json': 'small.model3.json',
        # 构图在真实角色区（char_size × char_size*0.8）上标定：内容占区高 93%、上下居中
        # （实测 bbox=(94,9,258,254)：上留 9 / 下留 9、上半身质心 165.1 = 区中心）
        'fit_scale': 1.0768, 'fit_offset_x': -0.0077, 'fit_offset_y': -0.0367,
        'normal_face': None,          # 模型默认值就是日常状态
        # 参数全是标准命名（实测头角度就是 ParamAngleX/Y/Z，画面差 23/14/27），不需要别名表
        'aliases': {}, 'has_motions': True, 'click_react': False,
        'entrance_sec': 2.35,         # 入场动作 eat_rice 全长 2.35 秒
        # 钢盆改成了装扮配件（见 FORMS 下面的 has_costumes / Dafeiyu 的 FORM_COSTUMES），
        # 所以这里不再配 click_exprs：点她＝纯动作反应（吃饭 / 吃token）
        'always_on': {'Param100': 0.0, 'Param101': 0.0},
        'has_costumes': True,         # 1 个槽位「头顶」：钢盆（写 Param89）
        # 表情映射（括号里是实测可见强度）：钢盆 12.5 / 生气 6.1 / 气泡 6.2 最明显，
        # 星星眼 0.38、爱心眼 0.21 很淡（她的眼睛在显示尺寸下太小）；滑动变阻器 6 档是彩蛋，不接情绪
        'emotion_pools': {
            'happy':     ['star_eyes'],     # 星星眼
            'relaxed':   [],
            'shy':       ['love_eyes'],     # 爱心眼
            'surprised': ['basin'],         # 钢盆（搞笑式惊吓）
            'worried':   [],
            'hurried':   [],
            'angry':     ['angry'],         # 用户彻底怒了
            'sleep':     [],                # 没有睡眠表情：睡眠靠每帧强制闭眼
        },
        'eye_owning': [],
        'sleep_expr': None,
        # 她自己的动作池（索引对应 model3.json 里 Action 组的顺序），菜单与自动动作都用它。
        # 只列单独播就看得见的：吃饭 / 吃token（转token 单播空转，已从 Action 组拿掉）
        'action_pool': [(0, '吃饭'), (1, '吃token')],
    },
    # 11/18 新增：B站@神宫凉子 原画、霓虹猫_NeonNeko 建模的「免费公皮」。
    # 注意：作者禁止二次发布 ⇒ 只能本地自用，不随发布包分发。
    # fit 实测标定（330×264 角色区，内容高 92.4%，上下各留 10/11 px）；
    # 参数名：模型里 AngleX 与 ParamAngleX 同时存在，但实测动的只有 AngleX。
    'big': {
        'label': '青春肥鱼',
        'dir': os.path.join('forms', 'big'), 'json': 'big.model3.json',
        'fit_scale': 1.0841, 'fit_offset_x': -0.0021, 'fit_offset_y': 0.0559,
        'normal_face': None,
        'aliases': {'ParamAngleX': 'AngleX', 'ParamAngleY': 'AngleY', 'ParamAngleZ': 'AngleZ'},
        # 这套公皮的『头』是 AngleX/Y/Z、『身体跟随』是 PositionX/Y/Z（见作者 vtube.json），
        # 引擎自带的 Drag 只写 ParamAngle*/ParamBodyAngle*，在这套上是空操作 ⇒ 自己补一份。
        'follow_drag': True,
        'manual_breath': True,        # 引擎自动呼吸幅度太小（4~23% 像素），改自己写正弦（7.6~45.8%）
        'idle_sway': True,            # 生物理太阻尼、没有成年鱼那种左右轻摆，补一个（±2 位置 / ±1.2 角度，周期 6 秒）
        'has_motions': True,
        'click_action': False,        # 点击不播 Action（脱捕 13 秒太长），只甩头 + 点击表情
        # 自己找事做：随机一个〔词〕动作 + 点击那套随机表情（不再播 13 秒的脱捕）
        'auto_actions': ['竖起食指', '抚胸', '狗尾草', '贴贴', '靠近他', '脱捕'],
        'click_react': True,          # 没有 Touch 组：点击靠程序化甩头 + 点击表情
        'click_exprs': ['圈圈眼', '屑屑眼', '＞＜'],
        'entrance_sec': 1.02,         # 入场播 举手切默认手（1.02 秒）
        'always_on': {},
        'has_costumes': True,
        # 表情强度实测（330×264）：黑脸 4.3% / 屑屑眼 0.52% / 圈圈眼 0.48% / ＞＜ 0.44% /
        # 爱心眼 0.17% / 流泪 0.15%；流冷汗、竖食指关、默认体型 ≈0（不用）；体型/裙子/尾巴/钢盆
        # 是换装或换体型，不进情绪池。
        'emotion_pools': {
            'happy':     ['＞＜', '爱心眼'],
            'relaxed':   ['屑屑眼'],
            'shy':       ['脸红'],
            'surprised': ['圈圈眼'],
            'worried':   ['流泪'],
            'hurried':   ['＞＜'],
            'angry':     ['黑脸'],
            'sleep':     [],
        },
        'eye_owning': [],             # 23 个表情都不写 ParamEye*Open，眨眼照常
        'sleep_expr': None,           # 没有睡眠表情：睡着靠每帧强制闭眼
        'action_pool': [(0, '脱捕')],
    },
}
FORM_ORDER = ['adult', 'medium', 'small', 'whale', 'big']
# 默认形态（10/11 用户拍板："把成年肥鱼设置成默认形象吧，首次开机就是成年肥鱼"）：
# 配置里没写过 form、或存了个认不出的名字时用它 —— 也就是新装/清空配置后的第一眼形象，
# 同时它就是「🐟 形象」菜单里的第一条。
DEFAULT_FORM = 'adult'

# 反预乘查表：_UNPREMUL[a] = round(255 * 65536 / a)（定点 16.16），a=0 时为 0。
# 帧数据保持预乘 alpha（Windows 分层窗口本就要求预乘），
# 只有 tk Label 降级路径需要直通 alpha，才用它换算。
_UNPREMUL = np.zeros(256, dtype=np.uint32)
for _i in range(1, 256):
    _UNPREMUL[_i] = round(255 * 65536 / _i)


def _unpremultiply(img):
    """预乘 alpha → 直通 alpha（仅降级用 Label 显示时调用）"""
    arr = np.array(img, copy=True)
    a = arr[..., 3]
    m = a > 0
    if m.any():
        sub = arr[..., :3][m].astype(np.uint32)
        sub *= _UNPREMUL[a[m]][:, None]
        sub >>= 16
        np.minimum(sub, 255, out=sub)
        arr[..., :3][m] = sub.astype(np.uint8)
    return Image.fromarray(arr, 'RGBA')

# 眼睛在模型画布（800×640，中心为原点）里的纵向位置：自画布顶部往下约 20 单位（≈画面高的 13%）。
# 用于把"注视基准行"随渲染构图一起换算 —— 放大（聚焦缩放）时基准线才会跟着脸走。
# 旧实现是按 char_size 的固定 16%（≈画面高 20%，落在脖子/上胸），偏高。
EYE_ROW_IN_CANVAS = 20.5
# 跟随鼠标的幅度：这只模型的角度响应比家族其它只大得多（同一输入摆幅约为阿尔卑斯的两倍），
# 所以把家族那套 (1.2, 1.0) 收敛下来。实测换算：系数每 0.1 ≈ 7.4° 摆幅
# （1.0 时 AngleX 摆幅约 74°，会被 ±30 的上限夹住；0.5 ≈ 37°）。嫌大继续调小。
DRAG_SCALE_X = 0.5
DRAG_SCALE_Y = 0.5
# 形象定位纠正（实测，只有本模型需要）：她按家族同一套自适应画出来只占显示高的 78%
# （内容高 188/240）、下边缘离输入框 31px；阿尔卑斯是占满高度(239)、底部留白 0。
# 注意：glScalef/glTranslatef 对它无效——model.Draw() 用模型自己的矩阵，会覆盖 GL 变换，
# 所以只能用模型 API（SetScale/SetOffset，绝对值语义、设一次即持久）。
# 装扮会把"内容有多高"改掉：兔耳 +9px、头顶鲸 +2、单边马尾 +1（把画面缩到 S=1.0 保证不裁边后
# 量出的 bbox 高：常态 188 → 197 / 190 / 189）。而上面这套构图是按"常态内容占满显示高度"定的，
# 于是头顶多出来的部分会被上边界截掉（兔耳实测被裁约 11px）。
# 下表 = "挂着这件装扮时改用哪套缩放/偏移"，实测得来：
#   缩放 = 让该装扮也刚好占满显示高度；
#   偏移 = 缩放后把内容底边重新贴回下边界（复测 bbox 顶边 y=1、底边 y=239，不越界）。
# 没列出的装扮不改变内容高度（猫猫/蝴蝶结/发箍/三副眼镜/墨爪/桌上鲸/深色桌布逐一量过 = 188），
# 沿用基准构图，画面一点不动。
# "手里拿着的东西"所在的槽位：动画（点她 / 主动做动作）播放期间，这些参数要让位，
# 否则它们会一直压着动画自带的手和道具 —— 实测：装猫爪时点她，自拍的手机完全不出现、
# 挤番茄酱的双手一直维持猫爪（`maoshou=1` 写满全程，而 8 段动画里没有一段会去改它）。
# 桌面显示槽（画笔/橡皮/撤回/收起巴菲）不让位：巴菲是"写 1 才收起"的反向开关，
# 停写会让它每次点她都弹回来；那几件也不跟动画抢参数。
# 默认收起的手部道具参数：模型出厂时她手里拿着一块点菜板（point=1），用户要求取消这个常态。
# 这里每帧写 0 把它收起来；只有挤番茄酱 Action_0/Touch_1 会主动把 point 压成 0，其余动作不碰它，
# 所以不冲突。想恢复出厂样子，把这一行删掉即可。
DEFAULT_OFF_PARAMS = {'point': 0.0}

HAND_SLOTS = {'item'}
# 说明：只有**手持道具**槽（猫爪/蛋包饭/剪刀手/点单）参与让位 ——
# 「魔爪」是**桌面摆件**、「桌面显示」槽（画笔/橡皮/撤回/收起巴菲）是**桌布上的图标**，
# 它们都不是手里拿的东西，动画期间照常显示（巴菲还额外是"写 1 才收起"的反向开关）。
# 判断"这段动画用不用手"的参数名：动画曲线里出现任意一个，就说明它要靠手演东西
# （实测：挤番茄酱/开盖/自拍/快速自拍 有；吹泡泡/喷水/入场/待机 一个都没有）。
# 用不到手的动画就**不该**碰她的配件——用户原话："吹泡泡糖用不到手，为什么动作期间手会变成原始常态"。
HAND_PARAMS = {'phone', 'phone2', 'phone3', 'phone4', 'phone5', 'phone6', 'phone7', 'shouji',
               'ji', 'danbaoX', 'danbaoY', 'danbaofan', 'danbaoz', 'point', 'pointZ',
               'keyboard', 'xbox', 'aixing', 'maoshou'}
COSTUME_FIT = {
    'bunny_sticker': (1.213, -0.100),   # 兔耳
    'whale':         (1.258, -0.075),   # 头顶鲸
    'side_ponytail': (1.265, -0.067),   # 单边马尾
    # 11/18 big 的体型切换：模型是在自己画布里缩，画布不变 ⇒ 人变小后离输入框越来越远。
    # 下面两个值按实测内容高反推（默认 244px、体型1 157px、体型2 66px，基准 93% 高、底边对齐 253）
    '体型1':         (1.684, -0.420),   # 小（bbox 实测 top8/bottom251，与默认构图一致）
    '体型2':         (4.008, -2.150),   # 超小（bbox 实测 top6/bottom250，与默认一致；注视偏移由 cur_fit_from_costume 那条修）
    # 成年肥鱼的 size_change：实测内容高 243→120px、底边都在 253 ⇒ 按 93% 高反推
    'size_change':   (2.345, -1.223),
}


# 脸部残留修复：触摸动作播完后这些参数会定格在末帧——实测阿尔卑斯 EyeLift 1.00→0.00、
# 希雅拉 EyeSmile 0→0.97 且 Mouth_Smile 0→1.00、洛洛 BrowLY/RY 0→0.50 且 Toungue 0→0.32、
# 莫娜卡 EyeSoft 1.00→0.00，全是永久挂着不回。Idling 只驱动角度/手臂、自动眨眼只写眼开合，
# 嘴由 App 拥有、部件开关由装扮逻辑管，所以脸这层没人管，得显式还原。
# 还原目标 = 下面这份"日常状态值" NORMAL_FACE：她入场播完、静置下来的样子。9/18 用探针跑真实渲染
# 循环实测得来（入场+1.5~2s 与入场+8~14s 两个窗口的中位数完全一致，说明早就稳了），只写死参数值、
# 不写死观感；没列出来的脸参数一律按 0 还原。
NORMAL_FACE = {
    # 实测日常状态值（入场+1.5~2.0s 与 入场+8~14s 两窗口中位数一致，41 个脸参数里只有这三项非零）
    "ParamEyeLOpen": 1.0,
    "ParamEyeROpen": 1.0,
    "ParamMouthForm": -0.5,
}
FACE_TOKENS = ('ParamEye', 'Param_EYE', 'ParamBrow', 'ParamMouth', 'ParamParm', 'ParamSay',
               'ParamFace', 'ParamSmile', 'ParamTear', 'ParamCheek', 'ParamTeeth', 'ParamToungue',
               'ParamSweat', 'ParamBlueFace', 'ParamBlush', 'ParamDrool')

# 情绪 → 表情池：每个情绪随机挑一个，且不跟上一个连抽同一个（同一情绪连着两次也有不同表情）。
# 池子里只放"脸部"表情（exp3 只写 Param*）：眼镜/贴纸/发箍归装扮，道具类（画笔/手机/蛋包饭…）
# 归「手持道具」装扮槽 —— 情绪挂着道具会很怪。
# 表情名 = expressions/<名>.exp3.json 的文件名（也是 model3.json 里注册的 Id）。
EMOTION_POOLS = {
    'happy':     ['excited', 'star_eyes', 'flowers', 'heartbeat'],
    'relaxed':   ['blank_eyes', 'playful', 'tongue'],
    'shy':       ['blush', 'love_eyes'],
    'surprised': ['exclaim', 'question', 'dizzy'],
    'worried':   ['sad', 'cry'],
    'hurried':   ['sweat', 'soul_out'],
    'angry':     ['angry', 'gloomy'],
    'sleep':     ['drool'],          # 睡眠固定这一个：它同时负责"闭眼口水"的观感
}
# 自己会写眼睛开合的表情：挂着期间必须关掉自动眨眼，否则眨眼在 Update 里每帧把它盖掉
# （"墨镜遮眼被眨眼盖过"就是这个毛病，装扮里写眼睛的也归这条规则管）
EYE_OWNING_EXPRESSIONS = {'excited', 'playful', 'dizzy', 'sunglasses'}

# 换表情要"旧的淡完再上新的"。
# 表情的淡入/淡出各是 1.0 秒（model3.json 里这几个表情的 FadeInTime/FadeOutTime 都是空的 → 用
# Cubism 默认值），所以换表情时两段淡化是交叉跑的：探针实测 new=tongue 替换 old=playful 时，
# 新表情的嘴已经开到 0.468（约 1.0s），旧表情的 Cheek21 还留着 0.96 —— 一张"单眼闭着咧嘴笑"的脸
# 上嘴突然被撑开，就是用户看到的"表情结束时嘴巴猛地张大一下"。
# 所以脸上已经有表情时，先把旧的按"回归常态"那套过渡淡掉（trans_dur_return = 0.8 秒），
# 淡完再由渲染循环把新表情挂上；只多出这一小段等待，换来的是任何两个表情都不再叠画。
EXPR_SWAP_WAIT = 0.85
# 点击反应的表情挂多久（之后自动回到 normal；用户要的是"点一下有个反应"，不是换脸）
CLICK_EXPR_HOLD = 2.2


def _parse_curve(segments):
    """把 motion3 的 Segments 解析成 [(t, v), ...] 关键帧。

    格式是 [t0, v0, 类型, 段..., 类型, 段...]：
      类型 0（线性/阶梯）= 两个数 [t, v]；
      类型 1（贝塞尔）  = 六个数 [c1x, c1y, c2x, c2y, t, v]（只取终点 t/v）。
    早先我按"时间必须递增"来猜段长，结果把 duration（如 5）当成值读进来、再被参数上限夹住，
    于是 `point` 没能归零 —— 这就是"挤番茄酱多出两只手"的根因。
    """
    if not segments or len(segments) < 2:
        return []
    keys = [(float(segments[0]), float(segments[1]))]
    i = 2
    while i < len(segments):
        typ = int(segments[i])
        i += 1
        if typ == 1 and i + 5 < len(segments):
            t, v = float(segments[i + 4]), float(segments[i + 5])
            i += 6
        elif i + 1 < len(segments):
            t, v = float(segments[i]), float(segments[i + 1])
            i += 2
        else:
            break
        keys.append((t, v))
    return keys


def _curve_value(keys, t):
    """按关键帧线性插值取值（超出范围取端点）"""
    if not keys:
        return 0.0
    if t <= keys[0][0]:
        return keys[0][1]
    for (t0, v0), (t1, v1) in zip(keys, keys[1:]):
        if t <= t1:
            if t1 <= t0:
                return v1
            k = (t - t0) / (t1 - t0)
            return v0 + (v1 - v0) * k
    return keys[-1][1]


def _hand_active_until(curves):
    """手部参数"还在用"的截止时刻（秒）。

    按**偏离动作起始值**算，不能按"非零"算：phone / danbaofan / aixing 这类参数整段恒定
    （phone 甚至恒为常态值 1.0），按非零算会把让位窗口拖到最后一帧，于是动作自带的
    "回到默认手形"那一段收尾会露着手演 —— 用户看到的就是"手机手 → 变成握笔 → 配件才回来"。
    实测三个手机动作：真正的手机手 phone2~phone7 在 79%~89% 处就归零了。
    """
    last = 0.0
    for _p, _ks in (curves or {}).items():
        if _p not in HAND_PARAMS or not _ks:
            continue
        _base = _ks[0][1]
        for _t, _v in _ks:
            if abs(_v - _base) > 0.5:
                last = max(last, _t)
    return last


def _resolve_param_names(actual_ids, aliases):
    """把模型的实际参数名解析成"我们的规范名"。
    返回 (param_ids, name_of)：
      param_ids = 与模型同序的规范名列表（_param_ids.index(规范名) 得到的下标可直接给 Get/SetParameterValue）
      name_of   = 规范名 → 模型里的真名（写参数时用它翻译）
    aliases 的方向是 **规范名 → 模型真名**（例：{'ParamEyeLOpen': 'EyeLOpen'}）。
    """
    actual_set = set(actual_ids)
    real_to_canon = {real: canon for canon, real in (aliases or {}).items() if real in actual_set}
    param_ids = [real_to_canon.get(a, a) for a in actual_ids]
    name_of = {canon: real for canon, real in zip(param_ids, actual_ids)}
    return param_ids, name_of


def _face_param_ids(param_ids, mouth_param):
    """挑出"脸"这一层的参数：眼/眉/嘴型/说话口型/脸型/泪/脸颊/牙/舌/汗/发青/脸红/口水。"""
    return [p for p in param_ids
            if p.startswith(FACE_TOKENS) and p not in ('ParamEyeBallX', 'ParamEyeBallY')
            and p != mouth_param]


def _missing_model_file(model_dir, json_name):
    """装载前的存在性预检：返回第一个缺失/读不了的文件（全都在就返回 None）。

    为什么必须做：live2d 的原生 `LAppModel.LoadModelJson()` 碰到缺文件**不是抛 Python 异常**，
    而是直接访问违例（0xC0000005）把整个桌宠进程带崩 —— faulthandler 栈停在
    `lapp_model.py LoadModelJson`，`try/except` 根本接不住。所以在调用它之前先把
    "素材不在/读不了"翻译成普通异常，交给上层回滚。
    只查存在性与可读性，不做完整性校验（贴图截断这类拦不住）。
    """
    path = os.path.join(model_dir, json_name)
    if not os.path.isfile(path):
        return path
    try:
        with open(path, "r", encoding="utf-8") as fh:
            md = json.load(fh)
    except Exception as e:
        return "%s（读不了：%s）" % (path, e)
    refs = md.get("FileReferences", {}) or {}
    want = []
    if refs.get("Moc"):
        want.append(refs["Moc"])
    want += list(refs.get("Textures") or [])
    for _motions in (refs.get("Motions") or {}).values():
        for _it in (_motions or []):
            if _it.get("File"):
                want.append(_it["File"])
    for _ex in (refs.get("Expressions") or []):
        if _ex.get("File"):
            want.append(_ex["File"])
    for rel in want:
        p = os.path.join(model_dir, rel)
        if not os.path.isfile(p):
            return p
    return None


class Live2DRenderer:
    def __init__(self, tk_root, form=DEFAULT_FORM):
        self.form = form if form in FORMS else DEFAULT_FORM
        self._thread = None
        self._cmd_q = []
        self._q_lock = threading.Lock()
        self._ready = False
        self._frame = None
        self._frame_lock = threading.Lock()
        self._on_frame = None
        self._exited = threading.Event()
        # 换形象的异步回执（10/12）：装载完某形态就写在 form_loaded；
        # 崩了就把原因留在 crash_note/crash_form —— 主线程据此决定"落盘+报成功"还是"回滚+提示"
        self.form_loaded = None
        self.crash_note = None
        self.crash_form = None   # 渲染线程真的退出（GL 上下文释放完）时置位
        self.face_row = None      # 注视基准行（渲染线程按当前构图更新，主线程读）
        self.entrance_until = 0.0  # 入场结束时刻；主线程据此把提示气泡压到入场之后（12/11）

    def enqueue(self, cmd):
        """线程安全地追加渲染命令"""
        with self._q_lock:
            self._cmd_q.append(cmd)

    def start(self, width=600, height=480, on_frame=None):
        self._cmd_q = []
        self._on_frame = on_frame
        self._exited.clear()
        def run(): _render_offscreen(self, width, height, self.form)
        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()
        self._ready = True

    def get_frame(self):
        with self._frame_lock:
            if self._frame is None: return None
            w, h, data = self._frame
        # 帧是预乘 alpha（分层窗口直接用）；tk Label 需要直通 alpha，这里换算
        return _unpremultiply(Image.frombuffer('RGBA', (w, h), data, 'raw', 'RGBA', 0, 1))

    def set_emotion(self, emotion):
        self.enqueue(('emotion', emotion))

    def set_mouth(self, val):
        self.enqueue(('mouth', val))

    def do_action(self, idx):
        """做一个动作（形象转换）：播一次模型自带动作，到点收道具、回待机。"""
        self.enqueue(('action', int(idx)))

    def set_costume(self, slot, name):
        """装扮配件：按槽位互斥，name=None 表示摘掉（该槽位参数写回 0）。"""
        self.enqueue(('costume', slot, name))

    def set_size(self, w, h):
        """显示尺寸：渲染区域按它 ×（聚焦缩放）推算，读回裁剪后仍是它 —— 放大也 1:1"""
        self.enqueue(('size', int(w), int(h)))

    def set_form(self, key):
        """换形态：交给渲染线程在**同一个 GL 上下文里**换模型（不重建线程/上下文/分层窗口）。

        10/12 加。旧做法要停线程、等它退出再重建上下文，而它偶尔卡在驱动里（停在 model.Draw），
        等不到就会建出第二个 GL 上下文 —— 轻则窗口消失、重则崩在 nvoglv64.dll。
        """
        self.enqueue(('form', key))

    def begin_click(self):
        self.enqueue(('click',))

    def track_mouse(self, mx, my):
        self.enqueue(('mouse', mx, my))

    def destroy(self, wait=0.0):
        """停渲染线程。wait>0 时等它真的退出再返回。

        为什么要等：GL 上下文是渲染线程建的，也只有它能安全释放。不等就起新线程，
        等于两份驱动状态（旧的在 teardown、新的在 set_mode/glInit）同时动手 ——
        用户日志里那些 nvoglv64.dll 访问冲突（0xc0000005）就是这种抢出来的。
        返回 True=已退出（或本来就没了）；False=超时。
        """
        self._ready = False
        self.enqueue(('quit',))
        if wait and self._thread is not None and self._thread.is_alive():
            return self._exited.wait(wait)
        return True

    def is_ready(self):
        return self._ready


def _render_offscreen(bridge, width, height, form_key=DEFAULT_FORM):
    """渲染线程入口：**上下文只建一次**（display + live2d init + FBO），
    之后在同一条线程、同一个 GL 上下文里反复调 `_render_form` 装载形态。

    10/12 改：换形象不再"销毁线程 + 重建上下文"。旧做法要先等旧线程退出再建新的，
    而它偶尔卡在显卡驱动里（faulthandler 抓到停在 `lapp_model.py Draw`），等不到就会
    建出第二个 GL 上下文 —— 轻则窗口消失、重则崩在 nvoglv64.dll。现在换形态只是
    在同一上下文里换模型，主线程也不再拆分层窗口，从根上消掉这条路径。
    """

    os.environ['SDL_VIDEO_WINDOW_POS'] = '-9999,-9999'
    # 只初始化 display：pygame.init()/quit() 是**全库级**的，会顺手把主线程正在用的
    # pygame.mixer（音乐播放和 TTS 都走它）一起初始化/销毁 —— 换形象时音乐就哑了
    pygame.display.init()
    pygame.display.set_mode((width, height), DOUBLEBUF | OPENGL | HIDDEN)

    live2d.init()
    live2d.glInit()
    fbo = glGenFramebuffers(1); tex = glGenTextures(1)
    glBindFramebuffer(GL_FRAMEBUFFER, fbo)
    glBindTexture(GL_TEXTURE_2D, tex)
    glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, width, height, 0, GL_RGBA, GL_UNSIGNED_BYTE, None)
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR)
    glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR)
    glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0)
    # Live2D 的遮罩(clipping mask)依赖模板缓冲：离屏 FBO 必须挂 depth-stencil，
    # 否则被遮罩裁掉的部分（描边/阴影网格）会露出来，放大后尤其明显
    rbo = glGenRenderbuffers(1)
    glBindRenderbuffer(GL_RENDERBUFFER, rbo)
    glRenderbufferStorage(GL_RENDERBUFFER, GL_DEPTH24_STENCIL8, width, height)
    glFramebufferRenderbuffer(GL_FRAMEBUFFER, GL_DEPTH_STENCIL_ATTACHMENT, GL_RENDERBUFFER, rbo)
    glBindFramebuffer(GL_FRAMEBUFFER, 0)

    glClearStencil(0)
    glViewport(0, 0, width, height)
    glMatrixMode(GL_PROJECTION); glLoadIdentity(); glOrtho(0, width, height, 0, -1, 1)
    glMatrixMode(GL_MODELVIEW); glLoadIdentity()
    clock = pygame.time.Clock()
    try:
        while bridge._ready:
            _next = _render_form(bridge, width, height, fbo, clock, form_key)
            if not _next:
                break                      # None = 该退出了（quit 命令或线程被叫停）
            form_key = _next

    except Exception as e:
        import traceback
        _tb = traceback.format_exc()
        bridge.crash_note = "%s: %s" % (type(e).__name__, e)   # 留给主线程：据此回滚 + 提示
        bridge.crash_form = form_key
        log.error("[Live2D] 渲染线程异常退出（正在装载 %s）：%s\n%s", form_key, e, _tb)
        print(f'[Live2D] CRASH: {e}')
        traceback.print_exc()
    finally:
        # 【收尾顺序是关键】所有 native 资源都必须在"GL 上下文还活着 + 还在这个线程里"
        # 的时候释放掉，上下文最后才销毁。否则这些东西会被 Python 的 GC 拖到进程退出时
        # 才析构，那时上下文早没了 —— 析构里的 GL 调用直接变成访问冲突：
        # 用户日志里退出时崩在 nvoglv64.dll（0xc0000005）就是这么来的。
        # 实测：这一步之前"启动→退出"必崩（3/3），按这个顺序放干净后不再崩。
        glDeleteFramebuffers(1, [fbo]); glDeleteTextures([tex]); glDeleteRenderbuffers(1, [rbo])
        glFinish()                       # 等 GPU 队列排空再拆上下文
        live2d.glRelease()
        try:
            live2d.dispose()             # Cubism 框架 + native 模型对象
        except Exception:
            pass
        gc.collect()                     # 当场回收，别留给进程退出时的最后一次 GC
        pygame.display.quit()            # 上下文最后销毁；只关 display，不动主线程的 mixer
        bridge._ready = False            # 线程没了就别再往里推命令
        bridge._exited.set()             # 告诉主线程：上下文释放完了，可以安全建新的



def _render_form(bridge, width, height, fbo, clock, form_key):
    """装载一个形态并跑它的帧循环。返回下一个形态 key（换形态）或 None（退出）。

    所有"形态相关"的东西都在这里建立：模型本体、参数表、构图、表情/动作/装扮/触摸的
    状态机、入场时序。所以换形态 = 重进本函数，而 GL 上下文与 FBO 一点没动。
    """
    FORM = FORMS.get(form_key) or FORMS[DEFAULT_FORM]
    model_dir = os.path.join(MODEL_ROOT, FORM['dir'])
    ALIASES = FORM.get('aliases') or {}
    always_on = dict(DEFAULT_OFF_PARAMS)
    always_on.update(FORM.get('always_on') or {})
    emo_pools = FORM.get('emotion_pools') or EMOTION_POOLS
    eye_owning = set(FORM.get('eye_owning') or EYE_OWNING_EXPRESSIONS)
    sleep_expr = FORM.get('sleep_expr', 'drool')
    # 先预检：缺文件的话原生装载会把进程带崩（见 _missing_model_file 的说明）
    _miss = _missing_model_file(model_dir, FORM['json'])
    if _miss:
        raise FileNotFoundError("形象素材缺失，装载中止：%s" % _miss)
    model = live2d.LAppModel()
    model.LoadModelJson(os.path.join(model_dir, FORM['json']))

    # 有的形态用引擎自动呼吸幅度太小（big：0~0.5 幅度只带动 4~23% 像素，成年是 37~58%），
    # 这类形态关掉自动呼吸，改由渲染循环自己按正弦写 ParamBreath（见 FORM['manual_breath']）。
    model.SetAutoBreathEnable(not FORM.get('manual_breath'))
    model.SetAutoBlinkEnable(True)

    # 参数名：先取模型实际参数名，再按形态的别名表翻译成"我们的规范名"。
    # 列表顺序与模型一致 ⇒ _param_ids.index(规范名) 拿到的下标可直接给 Get/SetParameterValue 用。
    try:
        _actual_ids = list(model.GetParamIds())
    except Exception:
        _actual_ids = []
    # 别名方向：ALIASES 是"规范名 → 模型真名"，_resolve_param_names 负责翻成我们要的两种视图
    _param_ids, _name_of = _resolve_param_names(_actual_ids, ALIASES)
    _setpv_raw = model.SetParameterValue

    def _setpv(name, value):
        """按规范名写参数：别名翻译 + 不存在的参数直接跳过（例：别的形态才有的 point/装扮参数）"""
        if isinstance(name, str):
            real = _name_of.get(name)
            if real is None:
                return
            _setpv_raw(real, value)
        else:
            _setpv_raw(name, value)

    model.SetParameterValue = _setpv

    if not FORM['has_motions']:
        # 这一形态没有动作素材（用户拍板：动作一个都不做）→ 引擎动作接口全部变空操作，
        # 入场/待机/点击的时序逻辑照常跑，只是不再播模型动作，观感全靠下面的每帧参数写入。
        model.StartMotion = lambda *a, **k: None
        model.StartRandomMotion = lambda *a, **k: None
        model.StopAllMotions = lambda *a, **k: None

    MOUTH_PARAM = next((p for p in ('ParamMouthOpenY', 'ParamParmOpenY') if p in _param_ids), None)

    cmd_idx = 0; mouse_x, mouse_y = 0.0, 0.0
    follow_now = {}      # follow_drag 形态的跟随量（逐帧平滑，键=参数名）
    pose_hold = {}       # 台词里的〔词〕→ 参数（保持型，每帧写）
    pose_defaults = {}   # 上面这些参数的原默认值，清掉时写回
    disp_w, disp_h = width, height   # 显示尺寸（主线程推送）
    act_w, act_h = width, height     # 活动渲染区域（FBO 分配尺寸为上限）

    # 当前生效的构图：**按形态取**（装扮会临时改小，见 COSTUME_FIT）
    cur_fit_scale = FORM['fit_scale']
    cur_fit_offset = FORM['fit_offset_y']
    cur_fit_from_costume = False   # 这套构图是不是 COSTUME_FIT 给的（用于注视基准行的换算）

    def apply_area():
        """按 显示尺寸 × 聚焦缩放 设定渲染区域；上限是 FBO 分配尺寸。
        这样任何缩放档位读回的都是显示尺寸的真实像素（不是把小块放大）。"""
        nonlocal act_w, act_h
        act_w = max(1, min(int(disp_w), width))
        act_h = max(1, min(int(disp_h), height))
        glViewport(0, 0, act_w, act_h)
        glEnable(GL_SCISSOR_TEST)
        glScissor(0, 0, act_w, act_h)          # 只清活动区域，别白清整个大缓冲
        glMatrixMode(GL_PROJECTION); glLoadIdentity()
        glOrtho(0, act_w, act_h, 0, -1, 1)
        glMatrixMode(GL_MODELVIEW); glLoadIdentity()
        # 注视基准行（画面像素，自窗口顶往下）：画布顶部 + 眼睛在画布里的偏移
        _sc = min(act_w / 800.0, act_h / 640.0) * 0.78
        # 注视基准行要在"未被纠正"的坐标里算，再套同一套 SetScale/SetOffset 变换
        _row = act_h * 0.5 - _sc * 320 + EYE_ROW_IN_CANVAS * _sc
        # 装扮纠正（COSTUME_FIT）的目标就是把内容重新填满画面、底边对齐，
        # 所以那一档的眼睛仍落在"未纠正"的位置；再乘 fit_scale 会把基准行推到画面外
        # （big 超小 4 倍缩放时实测：鼠标在上面才平视）。只在形态自身的构图下才换算。
        if not cur_fit_from_costume:
            _row = (_row - act_h * 0.5) * cur_fit_scale + act_h * 0.5 + cur_fit_offset * act_h * 0.5
        bridge.face_row = int(_row)
    active_scene = None
    expression_active = None   # 表情（场景）是否还挂着
    last_emo_expr = None       # 最近一次随机挑中的情绪表情（用于"不连抽同一个"）
    pending_expr = None        # 排队等着上场的表情 (名字, 可上场时刻)：见 EXPR_SWAP_WAIT
    blink_off = False          # 当前是否已关掉自动眨眼（眼睛归表情/装扮/睡眠所有时）
    sleep_eyes = False         # 睡眠时每帧强制闭眼（她没有 Sleep 动作）：挂着期间嘴归表情所有，App 说话值不得覆盖
    costume_slots = {}         # 装扮：{槽位: {参数: 值}}，每帧强制写入（动作会把参数顶掉）
    costume_rest = {}          # 装扮：{槽位: {参数: 原本的值}}，摘掉时还原成它
    costume_params = {}        # 上面各槽位合并后的写入表
    costume_names = {}         # 装扮：{槽位: [表情名…]}，用于按装扮重算构图
    hand_rest = {}             # 手里拿的东西：{参数: 原本的值}，动画期间淡出到它＝先放下
    hand_yield = 0.0           # 让位程度 0~1：渐变而不是瞬间切换（瞬间跳会"闪一下"）
    need_hand_yield = False    # 当前这段动画到底用不用手（用不到就不碰配件）
    hand_busy_until = 0.0      # 本段动画手部参数还在用的截止时刻（到点配件就回来）

    action_props = {}          # 本动作涉及的道具参数 → 动作结束时要还原成的值（动作前快照）
    action_start = 0.0         # 动作开始时间（用于按 elapsed 插值道具曲线）
    _idx_now = -1              # 当前动作索引（对应 action_curves）
    action_until = 0.0         # 动作预计结束时间
    # 平滑过渡（进入与退出）
    trans_start = 0; trans_dur = 0.5
    trans_dur_return = 0.8  # 回归常态的过渡时长（太短会显得被拽回去，太长像僵住）
    trans_from = {}; trans_to = {}
    face_restore_at = 0.0    # 触摸动作播完、开始还原的时刻
    click_react_until = 0.0  # 无动作形态：点击后甩头反应的截止时刻
    click_expr_until = 0.0   # 点击表情要挂到什么时候（到点自动回 normal）
    normal_face = {}         # 脸的还原目标 = 模型脸参数 × NORMAL_FACE（首次用到时按模型现状建）
    trans_return = False      # 是否处于回归中性的过渡中
    # 预加载Scene参数（从 model3.json 读取，兼容命名文件）
    scene_params = {}
    m3_path = os.path.join(model_dir, FORM['json'])
    with open(m3_path, 'r', encoding='utf-8') as _f:
        _md = json.load(_f)
    scene_files = (_md.get('FileReferences', {}).get('Motions', {}) or {}).get('Scene', []) or []
    for i, sc in enumerate(scene_files):
        fpath = os.path.join(model_dir, sc['File'])
        try:
            with open(fpath,'r') as f:
                md = json.load(f)
            scene_params[i] = {c['Id']: c['Segments'][1] for c in md['Curves']}
        except: pass
    # Touch 组各动作时长（点击/唤醒随机播放后，循环点前收尾）+ 是否用到手
    touch_durations, touch_needs_hands, touch_hand_until = [], [], []
    try:
        for _it in (_md.get('FileReferences', {}).get('Motions', {}).get('Touch', []) or []):
            with open(os.path.join(model_dir, _it['File']), 'r', encoding='utf-8') as _f:
                _mo = json.load(_f)
            touch_durations.append(_mo.get('Meta', {}).get('Duration', 0) or 0)
            touch_needs_hands.append(
                any(_c.get('Id') in HAND_PARAMS for _c in _mo.get('Curves', [])))
            _tc = {}
            for _c in _mo.get('Curves', []):
                if _c.get('Id') in HAND_PARAMS:
                    _ks = _parse_curve(_c.get('Segments', []))
                    if _ks:
                        _tc[_c['Id']] = _ks
            touch_hand_until.append(_hand_active_until(_tc))
    except Exception:
        pass
    # Action 组（形象转换用的"做事情"动作）：时长 + 道具参数曲线
    # 实测：引擎播这些动作时只驱动姿态/脸，道具参数一律不动（曲线/参数都在也不动）——
    # 所以道具由渲染端自己按关键帧插值写入（同装扮那套写法），播完写回 0。
    action_durations, action_curves, action_needs_hands = [], [], []
    action_hand_until = []     # 每段动作：手部参数偏离起始值的最后时刻（秒）
    try:
        for _it in (_md.get('FileReferences', {}).get('Motions', {}).get('Action', []) or []):
            with open(os.path.join(model_dir, _it['File']), 'r', encoding='utf-8') as _f:
                _mo = json.load(_f)
            action_durations.append(_mo.get('Meta', {}).get('Duration', 0) or 0)
            _curves = {}
            for _c in _mo.get('Curves', []):
                _pid = _c['Id']
                if _pid.startswith(FACE_TOKENS):
                    continue
                if _pid.startswith(('ParamAngle', 'ParamBodyAngle', 'ParamBreath', 'ParamEyeBall')):
                    continue
                _keys = _parse_curve(_c.get('Segments', []))
                if _keys:
                    _curves[_pid] = _keys
            action_curves.append(_curves)
            # action_curves 里已经滤掉了脸/角度，剩下的基本就是道具参数 → 用不用手一眼可判
            action_needs_hands.append(any(_p in HAND_PARAMS for _p in _curves))
            action_hand_until.append(_hand_active_until(_curves))
    except Exception:
        pass

    # 模型默认参数即中性：所有动作/表情结束后的统一回归目标
    defaults = {pid: model.GetParameterValue(i) for i, pid in enumerate(_param_ids)}
    # 这一形态的"日常脸"：配了就用配的，没配就用模型自己的默认值（无动作素材的形态属于这种）
    _face_ids = _face_param_ids(_param_ids, MOUTH_PARAM)
    if FORM.get('normal_face'):
        FORM_NORMAL_FACE = {p: FORM['normal_face'].get(p, 0.0) for p in _face_ids}
    else:
        FORM_NORMAL_FACE = {p: defaults.get(p, 0.0) for p in _face_ids}
    mouth_level = 0.0   # 嘴部开合目标（App 的 mouth 命令推送）
    mouth_disp = 0.0    # 实际写入值（速率限制 0.25/帧，避免闭嘴时一跳）
    try:
        # 形象定位纠正（该形态的构图，见 FORMS 里的 fit_scale/fit_offset_y）
        model.SetScale(cur_fit_scale)
        model.SetOffset(FORM.get('fit_offset_x', 0.0), cur_fit_offset)
    except Exception:
        pass
    if FORM['has_motions']:
        model.StartMotion('FirstImpression', 0, 3)
        # 入场动作时长按形态取（见 FORMS 的 entrance_sec；没写的形态沿用鲸鱼娘那套）
        first_impression_end = time.time() + FORM.get('entrance_sec', 4.767)
    else:
        # 没有入场动作：给一小段"站定"时间就走同一套回归流程（收脸 + 进待机状态）
        first_impression_end = time.time() + 1.2

    # 入场结束时刻交给主线程（提示气泡要等入场播完再说）
    bridge.entrance_until = first_impression_end

    # 装载到位了（模型 + 参数表 + 构图 + 入场都就绪）才对外承认 —— 主线程看到它才落盘、才报成功
    bridge.form_loaded = form_key
    next_form = None      # 被要求换形态时记在这里；外层据此重进 _render_form
    try:
        while bridge._ready:
            clock.tick(60)

            while cmd_idx < len(bridge._cmd_q):
                cmd = bridge._cmd_q[cmd_idx]; cmd_idx += 1
                if cmd[0] == 'quit': bridge._ready = False; break
                elif cmd[0] == 'form':
                    # 换形态：**不重建线程/上下文**，记下目标后跳出帧循环，回外层重新装载模型
                    next_form = cmd[1]
                    break
                elif cmd[0] == 'emotion':
                    # 11/29：有的形态没有 exp3，情绪是动作组（阿尔卑斯的 Scene 10/11/13/14/17 等）。
                    # FORM['emotion_motions'] 形如 {'happy': ('Scene', 10), 'sleep': ('Sleep', 0)}。
                    _mm = FORM.get('emotion_motions')
                    if _mm is not None:
                        _emo = str(cmd[1] or 'normal')
                        active_scene = None
                        expression_active = None
                        trans_to = {}
                        trans_return = False
                        pending_expr = None
                        last_emo_expr = None
                        if _emo == 'sleep':
                            sleep_eyes = True
                            if 'sleep' in _mm:
                                _g, _i = _mm['sleep'][:2]
                                model.StartMotion(_g, _i, 5)
                        else:
                            sleep_eyes = False
                            if _emo in _mm:
                                _g, _i = _mm[_emo][:2]
                                model.StartMotion(_g, _i, 5)
                            elif FORM['has_motions']:
                                model.StartRandomMotion('Idling', 1)
                        continue
                    # 这只模型的表情是 .exp3.json（原生表达式，Add 混合，Update 时叠加一层）
                    # → 不再走"Scene 动作参数插值"，直接 SetExpression；不需要动用参数过渡
                    if cmd[1] == 'sleep':
                        # 她没有 Sleep 动作：表情 + 每帧强制闭眼当睡着
                        # （自动眨眼由下面"眼睛归属"统一关；醒来收到 normal 时走 else 分支复位）
                        active_scene = None
                        expression_active = None
                        trans_to = {}
                        trans_return = False
                        sleep_eyes = True
                        pending_expr = None            # 睡眠优先：还在排队的表情作废
                        last_emo_expr = sleep_expr
                        if sleep_expr:
                            model.SetExpression(sleep_expr)   # 没有睡眠表情的形态：只强制闭眼
                    elif cmd[1] in emo_pools:
                        _pool = emo_pools[cmd[1]]
                        if not _pool:
                            continue               # 这个形态没有对应表情：保持现状
                        _prev = pending_expr[0] if pending_expr else last_emo_expr
                        _cands = [e for e in _pool if e != _prev] or _pool
                        _pick = random.choice(_cands)
                        if last_emo_expr is None and pending_expr is None:
                            # 脸上没东西：直接上（正常路径，不加等待）
                            last_emo_expr = _pick
                            sleep_eyes = False
                            model.SetExpression(_pick)
                        else:
                            # 旧脸还挂着：先借"回归常态"那套过渡把它淡掉，淡完由渲染循环把新的挂上
                            # （直接 SetExpression 会两段 1.0 秒交叉淡化叠画，见 EXPR_SWAP_WAIT 注释）
                            # 注意 trans_from 必须在这之前取：此时参数里存的还是旧表情插值后的值，
                            # 由本过渡逐帧写回、平滑衰减；ResetExpressions 一调用就没了
                            if not normal_face:
                                normal_face = dict(FORM_NORMAL_FACE)
                            trans_from = {pid: model.GetParameterValue(i)
                                for i, pid in enumerate(model.GetParamIds())}
                            trans_to = dict(defaults)
                            if MOUTH_PARAM:
                                # 嘴交给这套过渡收回 0（同"表情结束"那条：模型默认嘴可能是张开的）
                                trans_to[MOUTH_PARAM] = 0.0
                            trans_to.update(normal_face)
                            trans_start = time.time()
                            trans_return = True
                            active_scene = None
                            expression_active = None
                            sleep_eyes = False
                            last_emo_expr = None
                            model.ResetExpressions()
                            pending_expr = (_pick, time.time() + EXPR_SWAP_WAIT)
                    else:
                        # 表情结束：从当前值平滑回归中性（模型默认参数）
                        trans_from = {pid: model.GetParameterValue(i)
                            for i, pid in enumerate(model.GetParamIds())}
                        trans_to = dict(defaults)
                        if MOUTH_PARAM:
                            # 嘴归 App 管（不说话恒为 0），但模型默认嘴是张开的（实测希雅拉默认 ParamMouthOpenY=1.0）：
                            # 直接回归默认会把嘴推到 1.0，0.8s 后过渡结束又被逐帧写入拉回 0 —— 看着就是"张一下又闭上"
                            trans_to[MOUTH_PARAM] = 0.0
                        if not normal_face:
                            normal_face = dict(FORM_NORMAL_FACE)
                        trans_to.update(normal_face)     # 脸回"日常状态"，其余照旧回默认值
                        trans_start = time.time()
                        trans_return = True
                        active_scene = None
                        expression_active = None
                        sleep_eyes = False
                        pending_expr = None          # 表情结束：排队中的脸也作废
                        last_emo_expr = None
                        model.ResetExpressions()
                        model.StartRandomMotion('Idling', 1)
                elif cmd[0] == 'action':
                    # 做动作（形象转换）：播一次，到点收回道具参数并回待机。
                    # 换新动作前先把上一个动作的道具还原——否则旧的蛋包饭/番茄酱/手柄会留在她身上
                    # 跟新动作叠在一起（"挤番茄酱出现四只手"就是这么来的，同装扮叠加一个道理）
                    for _ap, _av in action_props.items():
                        model.SetParameterValue(_ap, _av)
                    action_props = {}
                    action_until = 0.0
                    _idx = int(cmd[1])
                    if 0 <= _idx < len(action_durations):
                        active_scene = None
                        expression_active = None
                        trans_to = {}          # 动作期间不跑脸部回归过渡，交给它自己演
                        trans_return = False
                        model.StopAllMotions()
                        model.StartMotion('Action', _idx, 5)   # 必须高于待机的 4，否则被挂起
                        action_start = time.time()
                        _idx_now = _idx
                        action_until = action_start + action_durations[_idx] + 0.1
                        need_hand_yield = (_idx < len(action_needs_hands)
                                           and action_needs_hands[_idx])
                        hand_busy_until = (action_start + action_hand_until[_idx]
                                           if _idx < len(action_hand_until) else 0.0)
                        # 动作前快照：演完还原成"她原本的样子"（这些道具参数没有别的所有者，
                        # 一律写 0 会把常态值改掉——例如 point 常态就是 1.0）
                        action_props = {}
                        for _p in (action_curves[_idx] if _idx < len(action_curves) else {}):
                            if _p in _param_ids:
                                action_props[_p] = model.GetParameterValue(_param_ids.index(_p))
                elif cmd[0] == 'costume' and not FORM['has_costumes']:
                    pass          # 这一形态没有装扮配件，收到装扮指令直接忽略
                elif cmd[0] == 'costume':
                    # 装扮配件（按槽位互斥）：换的时候先把该槽位旧参数写回 0，再写新装扮；
                    # 然后每帧强制写入——动作会把这些参数顶掉（卡梅莉亚那套同理）
                    _slot = cmd[1]
                    _names = cmd[2] if isinstance(cmd[2], (list, tuple)) else ([cmd[2]] if cmd[2] else [])
                    _new_params = {}
                    for _nm in _names:
                        try:
                            with open(os.path.join(model_dir, 'expressions', _nm + '.exp3.json'),
                                      encoding='utf-8') as _f:
                                for _it in json.load(_f)['Parameters']:
                                    _new_params[_it['Id']] = _it['Value']
                        except Exception:
                            pass
                    # 记下"她原本的值"：有些装扮参数常态就不是 0（发箍 ParamCheek38 常态 3.0），
                    # 摘掉时写 0 反而会把常态的东西弄没——所以摘掉要还原成原本的值
                    _rest = costume_rest.setdefault(_slot, {})
                    # 正在播动画时不能拿"当前值"当原本的值：动作可能正把这个参数顶在别的值上
                    # （挤番茄酱会把 danbaofan 顶起来），记下来就会让蛋包饭之类一直粘着不走。
                    # 这种时候用模型默认值兜底 —— 装扮参数只被装扮和动画改过，默认值就是它原本的值。
                    _busy_now = bool((action_until and time.time() < action_until)
                                     or (face_restore_at and time.time() < face_restore_at))
                    for _p in set(_new_params) | set(costume_slots.get(_slot) or {}):
                        if _p not in _rest and _p in _param_ids:
                            if _busy_now:
                                _rest[_p] = defaults.get(_p, model.GetParameterValue(
                                    _param_ids.index(_p)))
                            else:
                                _rest[_p] = model.GetParameterValue(_param_ids.index(_p))
                    # 先把这个槽位"用过的参数"全部还原成原本的值，再叠上新装扮 ——
                    # 少了这一步，同槽位换装扮（圆眼镜→方眼镜）会两个都亮着（只剩"无"能全清）
                    _slot_params = {_p: _v for _p, _v in _rest.items()}
                    if _names:
                        _slot_params.update(_new_params)
                    costume_slots[_slot] = _slot_params
                    costume_params = {}
                    for _sp in costume_slots.values():
                        costume_params.update(_sp)
                    costume_names[_slot] = list(_names)
                    # 手里拿的东西 → 它们"原本的值"（放下时写回它）
                    hand_rest = {_p: costume_rest.get(_sl, {}).get(_p, 0.0)
                                 for _sl, _ps in costume_slots.items() if _sl in HAND_SLOTS
                                 for _p in _ps}
                    # 装扮会改内容高度（兔耳最明显）→ 重算构图，否则头顶多出来的会被上边界裁掉。
                    # 多件同时挂时取"缩得最狠的那件"的一套（它自带对应的偏移）。
                    # 只认"这个形态里真有这个表情文件"的装扮：换形态后存档里的旧选项
                    # （比如成年肥鱼的 body=体型2）不能套用它的 COSTUME_FIT，否则只是放大不改形
                    _fits = [COSTUME_FIT[_n] for _sl in costume_names.values()
                             for _n in _sl if _n in COSTUME_FIT
                             and os.path.isfile(os.path.join(model_dir, 'expressions', _n + '.exp3.json'))]
                    if _fits:
                        cur_fit_scale, cur_fit_offset = min(_fits, key=lambda _f: _f[0])
                        cur_fit_from_costume = True
                    else:
                        cur_fit_scale, cur_fit_offset = FORM['fit_scale'], FORM['fit_offset_y']
                        cur_fit_from_costume = False
                    model.SetScale(cur_fit_scale)
                    model.SetOffset(FORM.get('fit_offset_x', 0.0), cur_fit_offset)
                    apply_area()      # 注视基准行要跟着新构图一起重算
                elif cmd[0] == 'test_motion':
                    model.StartMotion(cmd[1], cmd[2], 5)
                elif cmd[0] == 'wake':
                    # 苏醒：**只睁眼 + 回常态，不播动作、不碰手部配件**。
                    # 这里原来是"随机播一段触摸动画"，而触摸动画会按自身曲线触发"手部配件让位"——
                    # 可触摸动画本身一个道具参数都不驱动（探针实测 phone4/phone6/ji/danbaoX 全程 0.00），
                    # 让位的结果只是把她手里的东西拿走、2.6~5.0 秒里没有任何东西顶上来
                    # （用户看到的就是"睡眠唤醒后双手消失一会儿又回来"；实测抽到番茄酱要 5.01s）。
                    # 所以醒来只做三件事：睁眼（睡眠期间每帧强制闭眼）、摘掉睡眠表情、解开让位。
                    active_scene = None
                    expression_active = None
                    trans_to = {}
                    trans_return = False
                    sleep_eyes = False           # 睁眼
                    pending_expr = None          # 醒来：睡眠前排队等着的脸作废
                    last_emo_expr = None
                    model.ResetExpressions()     # 摘掉睡眠表情（drool）
                    need_hand_yield = False      # 唤醒不算"她在用手"：手部配件不掉
                    hand_busy_until = 0.0
                    face_restore_at = 0.0        # 没播动作，不需要"等动作播完再收脸"
                    # 保证有待机在跑（若正有更高优先级的动作在播，引擎会忽略这次调用）
                    model.StartRandomMotion('Idling', 1)
                elif cmd[0] == 'click':
                    # 触摸：播随机触摸动画（优先级 5 立刻插入），并把 Idling 以更低优先级
                    # 排队 —— Touch 播完后由 Cubism 用动作自身的淡入淡出接管呼吸，
                    # 全程不 StopAllMotions、不写回参数：于是既没有呼吸瞬跳，
                    # 也不会在鼠标拖到极限时因"剥离 drag"算错基准位而前冲。
                    active_scene = None
                    expression_active = None   # 触摸/唤醒接管面部，表情不再拥有嘴
                    trans_to = {}
                    trans_return = False
                    # 先清掉当前动作（否则新一轮触摸会因优先级不高于它而被拒），再播触摸动作
                    model.StopAllMotions()
                    if touch_durations:
                        _ti = random.randint(0, len(touch_durations) - 1)
                        model.StartMotion('Touch', _ti, 3)
                        if FORM['click_react']:
                            # 没有触摸动作素材 → 用程序化的甩头代替（阻尼正弦，0.7 秒收回来）
                            click_react_until = time.time() + 0.7
                        _touch_dur = touch_durations[_ti]
                        need_hand_yield = (_ti < len(touch_needs_hands)
                                           and touch_needs_hands[_ti])
                        hand_busy_until = (time.time() + touch_hand_until[_ti]
                                           if _ti < len(touch_hand_until) else 0.0)
                    else:
                        # 没有动作素材的形态（中肥鱼/成年肥鱼）：点击全靠下面那段"点击表情"
                        model.StartRandomMotion('Touch', 3)
                        _touch_dur = 0.0
                        need_hand_yield = False
                        if FORM['click_react']:
                            # 保底：表情可能很淡（成年肥鱼那三个），再叠一次小幅甩头，点一下必定看得见
                            click_react_until = time.time() + 0.7
                    # 点击表情：两种形态通用（有动作的形态＝动作 + 表情一起上，用户拍板给小肥鱼配"钢盆"）
                    # ⚠ 这里必须直接 SetExpression(表情名)：不能投 ('emotion', 表情名) 命令 ——
                    # emotion 命令按"情绪词"（happy/shy…）分派，表情名不在 emo_pools 里会掉进
                    # else 分支被当成 normal 处理（＝立刻 ResetExpressions），表现就是"点了没反应"。
                    if FORM.get('click_exprs'):
                        _pick = random.choice(FORM['click_exprs'])
                        model.ResetExpressions()          # 旧脸先摘掉，避免两段淡入交叉叠画
                        model.SetExpression(_pick)
                        last_emo_expr = _pick
                        pending_expr = None
                        click_expr_until = time.time() + CLICK_EXPR_HOLD
                    # 脸会在动作末帧定格：记下动作时长，播完把脸还原回她的日常状态（NORMAL_FACE）
                    # （没有动作素材的形态不排这个还原：它会把刚挂上的点击表情按回常态）
                    face_restore_at = time.time() + _touch_dur if _touch_dur else 0.0
                elif cmd[0] == 'mouth':
                    mouth_level = float(cmd[1])  # 只记录，由每帧写入（见渲染循环）
                elif cmd[0] == 'mouse':
                    mouse_x, mouse_y = cmd[1], cmd[2]
                elif cmd[0] == 'pose':
                    # 保持型词（穿戴/姿态）：值直接来自模型 exp3，不换算；合并进表
                    for _pk, _pv in (cmd[1] or {}).items():
                        if _pk not in pose_defaults:
                            try:
                                pose_defaults[_pk] = model.GetParameterValue(_param_ids.index(_pk))
                            except Exception:
                                pose_defaults[_pk] = 0.0
                        pose_hold[_pk] = float(_pv)
                elif cmd[0] == 'pose_release':
                    # 只放掉指定的几个参数（定时动作/姿态到期时用），其它保持不动
                    for _pk in (cmd[1] or []):
                        if _pk in pose_defaults:
                            model.SetParameterValue(_pk, pose_defaults[_pk])
                            pose_defaults.pop(_pk, None)
                        pose_hold.pop(_pk, None)
                elif cmd[0] == 'pose_clear':
                    for _pk, _pd in pose_defaults.items():
                        model.SetParameterValue(_pk, _pd)
                    pose_hold.clear()
                    pose_defaults.clear()
                elif cmd[0] == 'size':
                    disp_w = max(1, min(int(cmd[1]), width))
                    disp_h = max(1, min(int(cmd[2]), height))
                    apply_area()
            with bridge._q_lock:
                bridge._cmd_q = bridge._cmd_q[cmd_idx:]
                cmd_idx = 0
            if next_form is not None:
                break                      # 换形态：交给外层重进 _render_form

            for event in pygame.event.get(): pass

            if first_impression_end and time.time() > first_impression_end:
                first_impression_end = 0
                bridge.entrance_until = 0.0
                model.StopAllMotions()  # 停掉循环的入场动作，Idling 接管
                model.StartRandomMotion('Idling', 4)
                # 入场末帧不是她的日常状态（实测莫娜卡/艾丽卡右眼停在 0.78、卡梅莉亚左眼停在 0.81
                # 就是大小眼），所以入场一结束就用同一套回归过渡把脸收回到 NORMAL_FACE，再由 Idling 接管
                if not normal_face:
                    normal_face = dict(FORM_NORMAL_FACE)
                trans_from = {p: model.GetParameterValue(_param_ids.index(p)) for p in normal_face}
                trans_to = dict(normal_face)
                trans_start = time.time()
                trans_return = True
                active_scene = None

            # 脸部还原：触摸动作播完 → 借回归过渡把脸插值回常态（姿态/呼吸/视线/嘴/部件不碰）
            if face_restore_at and time.time() >= face_restore_at:
                face_restore_at = 0.0
                if not trans_return:      # 正好有表情回归在跑，就让给它
                    if not normal_face:
                        normal_face = dict(FORM_NORMAL_FACE)
                    trans_from = {p: model.GetParameterValue(_param_ids.index(p)) for p in normal_face}
                    trans_to = dict(normal_face)
                    trans_start = time.time()
                    trans_return = True
                    active_scene = None
            if trans_to and (active_scene is not None or trans_return):
                _tdur = trans_dur_return if trans_return else trans_dur
                t = min(1.0, (time.time() - trans_start) / _tdur)
                if not trans_return:
                    t = t * t * (3.0 - 2.0 * t)  # 表情进入 smoothstep
                else:
                    # 动作残姿回归用缓出：先快后慢收尾，避免末尾被拽一下
                    t = 1.0 - (1.0 - t) ** 3
                for pid, target_val in trans_to.items():
                    if pid in ('ParamEyeBallX', 'ParamEyeBallY', 'ParamHat', 'ParamSunglass'):
                        continue  # 眼球/装扮参数由各自系统接管，不参与回归
                    if trans_return and pid == 'ParamBreath':
                        # 呼吸不参与回归：动作停止那一帧自动呼吸会突然加回来（实测单帧 +0.39），
                        # 强制拉回 0 再让 Idling 重启就会"泄气 + 顶一下"。交给 Idling 连续接管
                        continue
                    if trans_return and (pid.startswith('ParamAngle') or pid.startswith('ParamBodyAngle')):
                        # 姿态不参与回归：残姿留在动作末帧，鼠标 Drag 继续在其之上实时叠加
                        # （若把角度也拉回中性，drag 就只剩"标准位置"，动作残姿会被抹掉）
                        continue
                    if trans_return and pid == 'ParamSkirt':
                        continue  # 裙子交给物理，不拉回默认
                    cur = trans_from.get(pid, target_val)
                    model.SetParameterValue(pid, cur + (target_val - cur) * t)
                if t >= 1.0:
                    if trans_return:
                        trans_return = False
                    active_scene = None
                    trans_to = {}
            # 换脸排队：旧脸淡完（上面的回归过渡跑完）之后，才把排队的新表情挂上
            if pending_expr is not None and not trans_return and time.time() >= pending_expr[1]:
                last_emo_expr = pending_expr[0]
                pending_expr = None
                sleep_eyes = False
                model.SetExpression(last_emo_expr)
            # 动作结束（接缝）：**什么都不做**。
            # 动作按引擎自己的淡入淡出收尾（硬停/排队/交叉淡入都会让自动呼吸单帧顶 +0.33~0.64）；
            # 角度/裙摆残姿由 drag 按绝对位置继续叠加；呼吸交给引擎自动呼吸；嘴由下方"嘴部"一行管。
            # 早期那套"全参数回归 + 重启待机"的收尾已整段删除：它等于又引入一份同样宽的所有权冲突。
            # 嘴部：每帧写一次（动作播放时其曲线会覆盖本写入，动作结束后回到 App 值
            # 而不是停在动作末帧，避免"点完她嘴一直张着"）
            # 嘴部：只在 App 正在说话/正在收嘴时才写；其余时候把嘴交给"接缝回归插值"或"表情场景"。
            # （无条件每帧写会把表情场景的张嘴一帧抹掉 —— 实测 happy 表情 0.5s 后 ParmOpenY 0.500→0.000；
            #   也会在回归待机瞬间把表情撑开的嘴一帧闭死 —— 实测薇薇 1.000→0.000、艾丽卡 0.992→0.000）
            # 嘴的归属：①表情挂着 → 完全交给表情；②表情回归过渡中且没在说话 → 交给过渡（平滑收嘴）；
            #            ③其余情况（含过渡中正在说话）→ 由这里每帧写，收回动作末帧残留 + 跟 App 说话值
            if MOUTH_PARAM and active_scene is None and expression_active is None \
                    and (not trans_return or mouth_level > 0 or mouth_disp > 0):
                _mt = mouth_level
                mouth_disp += max(-0.25, min(0.25, _mt - mouth_disp))
                model.SetParameterValue(MOUTH_PARAM, mouth_disp)
            # 自动眨眼的归属：睡眠 / 自己写眼睛的表情（excited、playful、dizzy）/ 写眼睛的装扮（墨镜）
            # 挂着时一律关掉眨眼 —— 眨眼在 Update 里每帧覆盖眼睛参数，不关就会把"闭眼/遮眼"盖掉。
            # 状态没变就不重复调用（这只是个开关，但没必要每帧设一次）。
            _eyes_owned = (sleep_eyes or last_emo_expr in eye_owning
                           or 'ParamEyeLOpen' in costume_params or 'ParamEyeROpen' in costume_params)
            if _eyes_owned != blink_off:
                model.SetAutoBlinkEnable(not _eyes_owned)
                blink_off = _eyes_owned
            # 动画期间（点她 / 做动作）把"手里的东西"放下：朝它原本的值过渡，而不是直接写死——
            # 直接写会"闪一下"，不写又等于没放下（参数会保持上一个值）。所以做成 0.12 秒的淡出/淡回。
            _now = time.time()
            # ① 只有这段动画真的用手时才让位（吹泡泡/喷水/入场等一个手部参数都不动，配件该留着）
            # ② 让位截止点 = 手部参数"偏离起始值"的最后时刻（hand_busy_until，由动作曲线算出）：
            #    恒定参数（如 phone 恒为常态 1.0）不计入，动作自带的"回到默认手形"收尾也不再被盖住
            #    ⇒ 配件在动作演完之前就淡回来，不会先露出底层手形。
            # ③ 唤醒**不**走这条路（见上面 wake 分支）：醒来不播动作，配件一律不动。
            _busy = need_hand_yield and _now < hand_busy_until
            _target = 1.0 if _busy else 0.0
            if hand_yield != _target:
                _step = 1.0 / (0.12 * 60)          # 0.12 秒走完（要快：慢了会在动作收尾时露出底层手形）
                hand_yield = max(0.0, min(1.0, hand_yield +
                                          (_step if _target > hand_yield else -_step)))
            for _cp, _cv in costume_params.items():
                if hand_yield > 0.0 and _cp in hand_rest:
                    _rv = hand_rest[_cp]
                    model.SetParameterValue(_cp, _cv + (_rv - _cv) * hand_yield)
                    continue
                model.SetParameterValue(_cp, _cv)
            # 默认收起的东西（见 DEFAULT_OFF_PARAMS）：每帧写一次，但**装扮正在管这个参数时不写** ——
            # 否则会把装扮要的值盖掉（蛋包饭选项写的是 point=-1，被这里写成 0 就走样了）
            for _dp, _dv in always_on.items():
                if _dp not in costume_params:
                    model.SetParameterValue(_dp, _dv)
            if action_until:
                _el = time.time() - action_start
                if _el <= action_until - action_start:
                    _curves_now = action_curves[_idx_now] if 0 <= _idx_now < len(action_curves) else {}
                    for _ap in action_props:
                        model.SetParameterValue(_ap, _curve_value(_curves_now.get(_ap), _el))
                else:
                    # 演完：只把"动作自己插值写过的道具参数"还原成动作前的值；
                    # 姿势交给引擎自己的淡出 / 待机淡入接管 —— 硬停 + 把整套参数拉回去会让姿势瞬跳，
                    # 看起来就是"先跳回常态拿着笔和写字板、再变回猫爪"。
                    for _ap, _av in action_props.items():
                        model.SetParameterValue(_ap, _av)
                    action_props = {}
                    action_until = 0.0
                    # 动作刚结束：跟随的起点设成「动作停在哪」，下一帧从这里平滑接管
                    for _fk in ('ParamAngleX', 'ParamAngleY', 'ParamAngleZ',
                                'PositionX', 'PositionY', 'PositionZ'):
                        if _fk in _param_ids:
                            try:
                                follow_now[_fk] = model.GetParameterValue(_param_ids.index(_fk))
                            except Exception:
                                pass
            if sleep_eyes:
                model.SetParameterValue('ParamEyeLOpen', 0.0)
                model.SetParameterValue('ParamEyeROpen', 0.0)

            # 〔词〕保持的参数：每帧写，压住动作残留（穿戴/姿态不需要动画，值就是模型里的原值）
            for _pk, _pv in pose_hold.items():
                model.SetParameterValue(_pk, _pv)
            model.SetParameterValue('ParamEyeBallX', mouse_x)
            model.SetParameterValue('ParamEyeBallY', mouse_y)
            # 手动呼吸：0.1~1.0、周期 4 秒（实测画面变化 7.6~45.8%，接近成年鱼的 37~58%）
            if FORM.get('manual_breath'):
                model.SetParameterValue('ParamBreath',
                                        0.55 + 0.45 * math.sin(time.time() * 2 * math.pi / 4.0))
            if active_scene is None:
                model.Drag(mouse_x * DRAG_SCALE_X, mouse_y * DRAG_SCALE_Y)
            # 动作（自带角度曲线的，如脱捕）播放期间让位：让动作独占 Angle/Position，
            # 否则我们的跟随会在动作结束那一帧突然接管，出现整段 15° 的瞬跳（实测 17.1°/帧）。
            _action_busy = bool(action_until) and time.time() < action_until
            if FORM.get('follow_drag') and not _action_busy:
                # 这几套模型的头部/身体参数不叫 ParamAngle*（公皮：AngleX* 是头、PositionX* 是身体），
                # 引擎的 Drag 写不到 ⇒ 按作者 vtube.json 的映射自己写一份，带 0.2 的逐帧平滑（≈VTS 的 Smoothing 20）。
                _dx = mouse_x * DRAG_SCALE_X
                _dy = mouse_y * DRAG_SCALE_Y
                for _k, _v in (('ParamAngleX', _dx * 30.0),
                               ('ParamAngleY', _dy * 30.0),
                               ('ParamAngleZ', -_dx * _dy * 30.0),
                               ('PositionX', _dx * 30.0),
                               ('PositionY', _dy * 30.0),
                               ('PositionZ', -_dx * _dy * 30.0)):
                    _cur = follow_now.get(_k, _v)
                    _new = _cur + (_v - _cur) * 0.2
                    follow_now[_k] = _new
                    model.SetParameterValue(_k, _new)
                # 轻微左右摆（呼吸带动的那种"活着的晃"）：叠加在跟随值上，周期 6 秒。
                # 成年鱼靠物理链自带这种摆动，big 的物理更阻尼、看不出来，所以这里补一个。
                if FORM.get('idle_sway'):
                    _st = time.time()
                    model.SetParameterValue('PositionX',
                                            follow_now.get('PositionX', 0.0)
                                            + 5.5 * math.sin(_st * 2 * math.pi / 3.0))
                    model.SetParameterValue('ParamAngleZ',
                                            follow_now.get('ParamAngleZ', 0.0)
                                            + 3.3 * math.sin(_st * 2 * math.pi / 3.0 + 0.6))
            if click_expr_until and time.time() >= click_expr_until:
                click_expr_until = 0.0
                bridge._cmd_q.append(('emotion', 'normal'))   # 点击反应到期：表情收回常态
            if click_react_until:
                if time.time() < click_react_until:
                    # 阻尼正弦：0 → 最大 → 0；**叠加**在跟随值之上，不写绝对值——
                    # 写绝对值会把头先顶到 0（看起来「目视前方」），结束时再跳回跟随（实测 5~9°/帧）。
                    _rp = 1.0 - (click_react_until - time.time()) / 0.7
                    _sw = math.sin(_rp * math.pi * 1.6) * 6.0 * (1.0 - _rp)
                    if FORM.get('follow_drag'):
                        model.SetParameterValue('ParamAngleZ', follow_now.get('ParamAngleZ', 0.0) + _sw)
                        model.SetParameterValue('ParamAngleX', follow_now.get('ParamAngleX', 0.0) + _sw * 0.4)
                    else:
                        model.SetParameterValue('ParamAngleZ', _sw)
                        model.SetParameterValue('ParamAngleX', _sw * 0.4)
                else:
                    click_react_until = 0.0
            model.Update()
            glBindFramebuffer(GL_FRAMEBUFFER, fbo)
            glClearColor(0.0, 0.0, 0.0, 0.0)
            glClear(GL_COLOR_BUFFER_BIT | GL_STENCIL_BUFFER_BIT)   # 模板也要清，遮罩才干净
            glLoadIdentity()
            s = min(act_w/800, act_h/640) * 0.78
            glTranslatef(act_w/2, act_h*0.50, 0); glScalef(s, s, 1)
            model.Draw()
            glFlush()

            # 读回：渲染区域恒等于显示尺寸（已去掉聚焦缩放），直接整块读
            crop_w, crop_h = act_w, act_h
            buf = glReadPixels(0, 0, crop_w, crop_h, GL_RGBA, GL_UNSIGNED_BYTE)
            arr = np.ascontiguousarray(
                np.frombuffer(buf, dtype=np.uint8).reshape(crop_h, crop_w, 4)[::-1])
            rgba = arr.tobytes()   # FBO 本身就是预乘 alpha，分层窗口要的正是这个
            with bridge._frame_lock:
                bridge._frame = (crop_w, crop_h, rgba)
            cb = bridge._on_frame
            if cb is not None:
                try: cb(crop_w, crop_h, rgba)
                except Exception: pass
            glBindFramebuffer(GL_FRAMEBUFFER, 0)

    finally:
        # 模型自己的 native 资源必须趁上下文还活着、还在本线程时释放（否则会被 GC 拖到
        # 进程退出时才析构，那时上下文早没了 → 析构里的 GL 调用直接访问冲突）
        try:
            model.DestroyRenderer()
        except Exception:
            pass
    return next_form
