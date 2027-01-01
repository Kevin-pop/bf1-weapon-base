"""Standalone trilingual (zh_CN / zh_TW / en) glossary for BF1 / Frostbite 3 EBX classes & fields."""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

_GLOSSARY_PATH = Path(__file__).resolve().parent / "data" / "param_glossary.json"
_USER_GLOSSARY_PATH = Path(__file__).resolve().parent / "data" / "param_glossary.user.json"
_EXTRA_GLOSSARY_DIRS: tuple[str, ...] = ()


def set_extra_glossary_dirs(dirs: list[str | Path] | set[str | Path] | None) -> None:
    """Register extra directories (e.g. FMM Mods dir) to auto-load *.glossary.json overlays."""
    global _EXTRA_GLOSSARY_DIRS
    norm = tuple(sorted({str(Path(d).resolve()) for d in (dirs or []) if d and Path(d).is_dir()}))
    if norm != _EXTRA_GLOSSARY_DIRS:
        _EXTRA_GLOSSARY_DIRS = norm
        load_glossary.cache_clear()

# Phrase-level Simplified -> Traditional overrides for BF1 terminology
_S2T_PHRASES: list[tuple[str, str]] = [
    ("后坐力", "後座力"),
    ("后座力", "後座力"),
    ("手雷", "手榴彈"),
    ("导弹", "飛彈"),
    ("皮肤", "塗裝"),
    ("默认", "預設"),
    ("组件", "元件"),
    ("字段", "欄位"),
    ("客户端", "用戶端"),
    ("服务端", "伺服器端"),
    ("网络", "網路"),
    ("性能", "效能"),
    ("禁用", "停用"),
    ("哈希", "雜湊"),
    ("掩码", "遮罩"),
    ("引脚", "腳位"),
    ("图标", "圖示"),
    ("界面", "介面"),
    ("刹车", "煞車"),
    ("通常无需改动", "通常無需更動"),
]

# Single-character Simplified -> Traditional translation table covering UI/game vocabulary
_S2T_SRC = (
    "万与专东丝两严丧个丰临为丽举义乌乐乔习乡书买乱争于亏云亚产亩亲亿仅从仑仓仪们价众优伙会伞伟传伤伦伪伯伴伸似但位低住体何余佛作你佣佩佳使例供依侠侦侧侨侣侥"
    "俄俊俗保信俩俭修俯俱仓个倍倒候借倦伦值倾假伟偏做停健偶偷偿储催傲傻像僚僧僵儿允元兄充兆先光克免兑党兰关兴养兽内冈册再写军农冠冬冰冲决况冷净凄准凉凌减凑"
    "凝几凡凤凭凯凳凶凸凹出击函刀分切刊刑划列刘则刚创初删判刨利别刮到制刷券刹刺刻剂剃削前剐剑剔剖剥剧剩剪副割剽劝办功加务劣动助努劫励劲劳势勃勇勉勋勒勘募勤"
    "勺勾匀包匆匈化北匙匠匣匪汇匮匹区医匿十千升午半华协卑卒卓单卖南博卜占卡卢卫印危即却卷厂厅历厉压厌厕厘厚原厢厦厨厩去县参又叉及友双反发叔取受变叙叠口古句"
    "另只叫召叮可台史右叶号司叹叽吁吃各合吉吊同名后吏吐向吓吗君吝吞吟否吧吨吩含听吭吮启吱吴吵吸吹吻吼呀呆呈告呐呕员呛呜呢周味呵呼命咀咂咆和咎咏咐咒咕咖咙咨"
    "咪咬咯咱咳咸咽哀品哄哆哇哈哉响哎哑哒哔哗哟哥哦哨哩哪哭哲哺哼唁唆唇唉唐唤唬售唯唱唾啃商啊啡啤啥啦啪啬啸啼喀喂善喇喉喊喋喜喝喧喻丧乔单营嗅呛吗嗓嗔嗜嗟嗡"
    "嗣嗤嗦嗨嗯嘘嘛嘀器噩噪噬喷吨吓嚎嚏嚓嚣回因团囤园困囱围固国图圃圆圈土圣在圭地场圾址均坊坎坏坐坑块坚坛坝坞坟坠坡坤坦坪坯坷垂垃垄型垒垛垢垦垫垮埃埋城域埠"
    "培基堂堆堕堡堤堪堰堵塌塑塔涂塘塞填尘境墓墙增墨墩壁坛壑压垒坏垄壮声壳壶处备复夏夕外多夜够大天太夫央失头夷夸夹夺奖套奥女奴奶奸她好如妇妈妖妙妥妨妮妹妻姆"
    "始姐姑姓委姿威娃娄娇娘娜娟娱娶婴婶媒嫁嫌嫩子孔孕字存孙孝孟季孤学孩孵宁它宇守安宋完宏宗官宙定宛宜宝实宠审客宣室宪宫害宴宵家容宽宾宿寂寄密富寒寓寝察寡寥"
    "寨寸对寺寻导寿封射将专尉尊小少尔尖尘尚尝尤就尺尼尽尾局层居屈屋屎屏屑展属屠山岁岂岗岛岩岭岳岸峡峰峻崇崎崖崩崭嵌巍川州巡工左巧巨巩巫差己已巴巷币市布帅师"
    "希帐帕帖帘帝带帧席帮常帽幅幕干平年并幸幻幼幽广庄庆庇床序库应底店庙府庞废度座庭庵庶康庸廉廊廓延建开异弃弄弊式引弗弘弟张弥弦弧弯弱弹强归当录形彦彩彬彭彰"
    "影役彻彼往征径待很律徐徒得徘徙从御复循微德徽心必忆忌忍志忘忙忠忧快忱念忽怀态怒怕怜思怠急怎怨总恳恶恼悄悉悔悟悠患悦悬悯悲悴情惊惑惜惠惧惨惩惫惬惭惯惰想"
    "惹愁愈愉意愚感愧慈慎慕慢慧慨慰庆慷憋憎怜凭憔懈应懊懂懒恳懦惩怀悬忏惧慑恋戈戏成我戒战截戳户房所扁扇手才扎扑扒打扔托扛扣执扩扫扬扭扮扯扰扳扶批找承技抄把"
    "抑抓投抖抗折抚抛抠抡抢护报披抬抱抵抹押抽拂担拆拉拌拍拐拒拓拔拖拘拙招拜拟拢拣拥拦拧拨择括拭拳拴拷拼拾拿持挂指按挑挖挚挛挤挥挪振挺挽捂捅捆捉捍捎捏捐捕捞"
    "损捡换捣捧据捶捷捻掀掂授掉掌掏排掖掘掠探接控推掩措掷掸掺揉描提插揖扬换握揣揩揪揭援揽搀搁搂搅搏搓搜搞搬搭携摄摆摇摊摔摘摧摩摸摹撑撒撕撞撤撩撬播撮撰扑撵"
    "操擒担据挤擦拟搁掷扩摆攀攒攘摄攒支收改攻放政故效敌敏救教敛敞敢散敦敬数敲整敷文斋斑斗料斜斥断斯新方施旁旅旋族旗无既日旦旧旨早旬旱时旺昂昆昌明昏易昔星映"
    "春昨昭是昼显晃晋晒晓晕晚晨普景晰晴晶智暂暑暖暗畅暮暴曙曲更书曼曾替最月有朋服朗望朝期木未末本术朱朴机朽杀杂权杆李杏材村杖杜束杠条来杨杯杰松板极构析枕林"
    "枚果枝枢枪枫架柏某染柔柜柠查柬柱柳柴标栈栋栏树栖样根格栽桃框案桌桐桑档桥桩桶梁梅梦梯械梳检棉棋棍棒棕棚森棱棵棺椅植椎椒椰椭楼概榜榨荣榴槽模横樱橡橱权欠"
    "次欢欣欧欲欺款歇歉歌止正此步武歧歪岁历归死殊残段杀壳毁母每毒比毕毛毫氏民气氢氧氨氮氯水永汁求汇汉汗污江池汤汪汰汽沃沈沉沐沙沟没沫沮河沸油治沼沾沿泄泉泊"
    "法泛泡波泣泥注泪泰泳泵泻泼泽洁洋洒洗洛洞津洪洲活洼洽派流浅浆浇浊测济浑浓浙浚浦浩浪浮浴海浸涂消涉涌涎涕涛涝润涨涩涯液涵涸淀淋淑淘淡淤净淫深混添清渊渍渐"
    "渔渗渠渡渣温港渴游渺湃湍湖湘湛湾湿溃溅溉源溜溢溪溯溶溺满滤滥滨滩滴滚漂漆漏演漠漫漱涨漾潘潜潮澄澈澎澜澡泽澳激浊浓湿济涛滥滨滩灌火灭灯灰灵灶灼灾灿炉炊炎"
    "炒炭炮炸点炼炽烂烈烘烤烦烧热焦焰然煌煎煞煤照煮煽熊熏熔熙熟燃燕燥爆爪爬爱爵父爷爸爽片版牌牙牛牡牢牧物牲牵特牺犀犬犯状犹狂狐狗狠独狭狮狱狼猎猛猜猪猫献猴"
    "玄率玉王玩玫环现玲玻珊珍珠班球理琉琐琢琳琴琼瑞瑟瑰瑶璃瓜瓦瓶瓷甘甚甜生用甩田由甲申电男甸画畅界畏畔留畜略番畸疆疏疑疗疙疚疟疫疲疼疾疹痛痢痪痰痴痹瘟瘤瘦"
    "瘫瘾白百的皆皇皮皱盈益盏盐监盒盔盖盘盛盟目盲直相盾省眉看真眠眼着睁睡督睦睫睬瞄睹瞎瞒瞩矛矢知矫短矮石矿码砂砌砍研砖砚破砸砾础硅硕硝硫硬确硼碎碗碟碧碰碱"
    "碳磁磨磷示礼社祖祝神祟祥票祭禁祸福禅禽禾秀私秋科秒秘租秤秦秧秩积称移稀程稍税稚稳稿稻稼稽穆穴究穷空穿突窃窄窍窑窒窗窝立站竞章童端竭竹笑笔笛符笨第笼等筋"
    "筑筒答策筛筹签简算管箭箱篇篮篱米类粉粒粗粘粮粹精糊糕糖糟糠系素索紧紫累繁纠红纤约级纪纬纯纱纲纳纵纷纸纹纺纽线练组绅细织终绊经结绕绘给绚络绝绞统丝继绩绪"
    "续绮绯绰绳维绵绷综绿缀缓缔编缘缚缝缠缩缴罐网罗罚罢罩罪置署羊美羞群羡义羽翁翅翔翘翻老考者耐耕耗耳耸耻耽职联聘聚聪肉肌肋肖肚肛肝肠股肢肤肥肩肯育肺肾肿胀"
    "胁胃胆背胎胖脉脊脚脱脯脸脾腊腐腔腕腥脑肿腰腹腾腿臂臆臣自臭至致臼与兴举旧舌舍舒舞舟航舰舱般舵船艇良色艳艺节芒花芳苍苏苗若苦英茂范茄茅茎茧茶草荒荣药荷莉"
    "莫莱获莹莺莽菇菊菌菜菠菩菱菲萌萍萎萝营萧萨落著葛葡董葬葱葵蒂蒙蒜蒲蒸蓄蓉盖蓝蓬蔑蔓蔗蔚蔬蔽蕉藏藤虎虚虫虹虾蚁蚂虽蚀蜂蛾蜗蜡蝇蝉蟹蠢血行街衡衣补表衫衬衰"
    "袋袍袖袜被袭裁裂装裕裤西要覆见观规视览觉角解言订计认讨让训议讯记讲讳讶许论讼讽设访诀证评诅识诈诉诊词译试诗诚话诞询该详语误说请诸诺读课谁调谅谈谊谋谍谎"
    "谐谓谜谢谣谨谬谷豆象豪猪貌贝贞负贡财责贤败账货质贩贪贫贬购贮贯贱贴贵贷贸费贺贼贾贿赂赃资赋赌赏赐赔赖赚赛赞赠赢赤赫走赴赶起趁超越趋趟足跃跌跑距跟跨跪路"
    "跳踏踢踩踪身躲车轧轨轩转轮软轰轻载较辅辆辈辉辑输辖辙辛辞辣辨辩辰辱边辽达迁迅过迈迎运近返还这进远违连迟追退送适逃选逊透逐递途通逛逝速造逢连逮逸逻逼遇遍道"
    "遗遥遭遮遵避邀那邦邪邮邻郁郊郎郑部郭都配酒酌酥酪酬酱酸酿醉醋醒采释里重野量金针钓钉钙钝钞钟钠钢钩钦钱钻铁铅铆铜铝铭铲银铸铺链销锁锄锅锋错锡锣锤锦键锯锰"
    "镇镜镰长门闪闭问闯闰闲间闷闸闹闻阀阁阅阉阔队防阳阴阵阶阻阿附际陆陈降限院除险陪陵陶陷隅隆随隐隔障隶难雀雁雄雅集雇雌雕虽双杂鸡离雪零雷雾需震霉霍露霸青静非"
    "靠面革靴鞋鞍音韵页顶项顺须顽顾顿颁颂预颅领颇颈颊频颗题额颜愿颠颤风飘飞食饥饭饮饰饱饲饵饶饺饼饿余馅馆馈馋首香马驱驳驴驶驹驻驼驾骂骄骆骇验骏骑骗骚骤骨高"
    "鬓斗闹鬼魂魅魔鱼鲁鲜鲤鲸鳄鸟鸡鸣鸭鸿鹅鹤鹰鹿麦麻黄黎黑默鼓鼠鼻齐齿龄龙龟"
)
_S2T_DST = (
    "萬與專東絲兩嚴喪個豐臨為麗舉義烏樂喬習鄉書買亂爭於虧雲亞產畝親億僅從侖倉儀們價眾優伙會傘偉傳傷倫偽伯伴伸似但位低住體何餘佛作你傭佩佳使例供依俠偵側僑侶僥"
    "俄俊俗保信倆儉修俯俱倉個倍倒候借倦倫值傾假偉偏做停健偶偷償儲催傲傻像僚僧僵兒允元兄充兆先光克免兌黨蘭關興養獸內岡冊再寫軍農冠冬冰沖決況冷淨淒準涼凌減湊"
    "凝幾凡鳳憑凱凳凶凸凹出擊函刀分切刊刑劃列劉則剛創初刪判刨利別刮到制刷券剎刺刻劑剃削前剮劍剔剖剝劇剩剪副割剽勸辦功加務劣動助努劫勵勁勞勢勃勇勉勛勒勘募勤"
    "勺勾勻包匆匈化北匙匠匣匪匯匱匹區醫匿十千升午半華協卑卒卓單賣南博卜占卡盧衛印危即卻卷廠廳歷厲壓厭廁厘厚原廂廈廚廄去縣參又叉及友雙反發叔取受變敘疊口古句"
    "另只叫召叮可台史右葉號司嘆嘰籲吃各合吉吊同名後吏吐向嚇嗎君吝吞吟否吧噸吩含聽吭吮啟吱吳吵吸吹吻吼呀呆呈告吶嘔員嗆嗚呢周味呵呼命咀咂咆和咎詠咐咒咕咖嚨咨"
    "咪咬咯咱咳鹹咽哀品哄哆哇哈哉響哎啞噠嗶嘩喲哥哦哨哩哪哭哲哺哼唁唆唇唉唐喚唬售唯唱唾啃商啊啡啤啥啦啪嗇嘯啼喀喂善喇喉喊喋喜喝喧喻喪喬單營嗅嗆嗎嗓嗔嗜嗟嗡"
    "嗣嗤嗦嗨嗯噓嘛嘀器噩噪噬噴噸嚇嚎嚏嚓囂回因團囤園困囪圍固國圖圃圓圈土聖在圭地場圾址均坊坎壞坐坑塊堅壇壩塢墳墜坡坤坦坪坯坷垂垃壟型壘垛垢墾墊垮埃埋城域埠"
    "培基堂堆墮堡堤堪堰堵塌塑塔塗塘塞填塵境墓牆增墨墩壁壇壑壓壘壞壟壯聲殼壺處備復夏夕外多夜夠大天太夫央失頭夷誇夾奪獎套奧女奴奶奸她好如婦媽妖妙妥妨妮妹妻姆"
    "始姐姑姓委姿威娃婁嬌娘娜娟娛娶嬰嬸媒嫁嫌嫩子孔孕字存孫孝孟季孤學孩孵寧它宇守安宋完宏宗官宙定宛宜寶實寵審客宣室憲宮害宴宵家容寬賓宿寂寄密富寒寓寢察寡寥"
    "寨寸對寺尋導壽封射將專尉尊小少爾尖塵尚嘗尤就尺尼盡尾局層居屈屋屎屏屑展屬屠山歲豈崗島岩嶺岳岸峽峰峻崇崎崖崩嶄嵌巍川州巡工左巧巨鞏巫差己已巴巷幣市布帥師"
    "希帳帕帖簾帝帶幀席幫常帽幅幕干平年並幸幻幼幽廣莊慶庇床序庫應底店廟府龐廢度座庭庵庶康庸廉廊廓延建開異棄弄弊式引弗弘弟張彌弦弧彎弱彈強歸當錄形彥彩彬彭彰"
    "影役徹彼往征徑待很律徐徒得徘徙從御復循微德徽心必憶忌忍志忘忙忠憂快忱念忽懷態怒怕憐思怠急怎怨總懇惡惱悄悉悔悟悠患悅懸憫悲悴情驚惑惜惠懼慘懲憊愜慚慣惰想"
    "惹愁愈愉意愚感愧慈慎慕慢慧慨慰慶慷憋憎憐憑憔懈應懊懂懶懇懦懲懷懸懺懼懾戀戈戲成我戒戰截戳戶房所扁扇手才扎撲扒打扔托扛扣執擴掃揚扭扮扯擾扳扶批找承技抄把"
    "抑抓投抖抗折撫拋摳掄搶護報披抬抱抵抹押抽拂擔拆拉拌拍拐拒拓拔拖拘拙招拜擬攏揀擁攔擰撥擇括拭拳拴拷拼拾拿持掛指按挑挖摯攣擠揮挪振挺挽捂捅捆捉捍捎捏捐捕撈"
    "損撿換搗捧據捶捷捻掀掂授掉掌掏排掖掘掠探接控推掩措擲撣摻揉描提插揖揚換握揣揩揪揭援攬攙擱摟攪搏搓搜搞搬搭攜攝擺搖攤摔摘摧摩摸摹撐撒撕撞撤撩撬播撮撰撲攆"
    "操擒擔據擠擦擬擱擲擴擺攀攢攘攝攢支收改攻放政故效敵敏救教斂敞敢散敦敬數敲整敷文齋斑斗料斜斥斷斯新方施旁旅旋族旗無既日旦舊旨早旬旱時旺昂昆昌明昏易昔星映"
    "春昨昭是晝顯晃晉曬曉暈晚晨普景晰晴晶智暫暑暖暗暢暮暴曙曲更書曼曾替最月有朋服朗望朝期木未末本術朱朴機朽殺雜權桿李杏材村杖杜束槓條來楊杯杰松板極構析枕林"
    "枚果枝樞槍楓架柏某染柔櫃檸查柬柱柳柴標棧棟欄樹棲樣根格栽桃框案桌桐桑檔橋樁桶梁梅夢梯械梳檢棉棋棍棒棕棚森棱棵棺椅植椎椒椰橢樓概榜榨榮榴槽模橫櫻橡櫥權欠"
    "次歡欣歐欲欺款歇歉歌止正此步武歧歪歲歷歸死殊殘段殺殼毀母每毒比畢毛毫氏民氣氫氧氨氮氯水永汁求匯漢汗污江池湯汪汰汽沃沈沉沐沙溝沒沫沮河沸油治沼沾沿泄泉泊"
    "法泛泡波泣泥注淚泰泳泵瀉潑澤潔洋灑洗洛洞津洪洲活窪洽派流淺漿澆濁測濟渾濃浙浚浦浩浪浮浴海浸塗消涉湧涎涕濤澇潤漲澀涯液涵涸淀淋淑淘淡淤淨淫深混添清淵漬漸"
    "漁滲渠渡渣溫港渴游渺湃湍湖湘湛灣濕潰濺溉源溜溢溪溯溶溺滿濾濫濱灘滴滾漂漆漏演漠漫漱漲漾潘潛潮澄澈澎瀾澡澤澳激濁濃濕濟濤濫濱灘灌火滅燈灰靈灶灼災燦爐炊炎"
    "炒炭炮炸點煉熾爛烈烘烤煩燒熱焦焰然煌煎煞煤照煮煽熊熏熔熙熟燃燕燥爆爪爬愛爵父爺爸爽片版牌牙牛牡牢牧物牲牽特犧犀犬犯狀猶狂狐狗狠獨狹獅獄狼獵猛猜豬貓獻猴"
    "玄率玉王玩玫環現玲玻珊珍珠班球理琉瑣琢琳琴瓊瑞瑟瑰瑤璃瓜瓦瓶瓷甘甚甜生用甩田由甲申電男甸畫暢界畏畔留畜略番畸疆疏疑療疙疚瘧疫疲疼疾疹痛痢瘓痰痴痹瘟瘤瘦"
    "癱癮白百的皆皇皮皺盈益盞鹽監盒盔蓋盤盛盟目盲直相盾省眉看真眠眼著睜睡督睦睫睬瞄睹瞎瞞矚矛矢知矯短矮石礦碼砂砌砍研磚硯破砸礫礎硅碩硝硫硬確硼碎碗碟碧碰鹼"
    "碳磁磨磷示禮社祖祝神祟祥票祭禁禍福禪禽禾秀私秋科秒秘租秤秦秧秩積稱移稀程稍稅稚穩稿稻稼稽穆穴究窮空穿突竊窄竅窯窒窗窩立站競章童端竭竹笑筆笛符笨第籠等筋"
    "築筒答策篩籌簽簡算管箭箱篇籃籬米類粉粒粗粘糧粹精糊糕糖糟糠系素索緊紫累繁糾紅纖約級紀緯純紗綱納縱紛紙紋紡紐線練組紳細織終絆經結繞繪給絢絡絕絞統絲繼績緒"
    "續綺緋綽繩維綿繃綜綠綴緩締編緣縛縫纏縮繳罐網羅罰罷罩罪置署羊美羞群羨義羽翁翅翔翹翻老考者耐耕耗耳聳恥耽職聯聘聚聰肉肌肋肖肚肛肝腸股肢膚肥肩肯育肺腎腫脹"
    "脅胃膽背胎胖脈脊腳脫脯臉脾臘腐腔腕腥腦腫腰腹騰腿臂臆臣自臭至致臼與興舉舊舌舍舒舞舟航艦艙般舵船艇良色艷藝節芒花芳蒼蘇苗若苦英茂范茄茅莖繭茶草荒榮藥荷莉"
    "莫萊獲瑩鶯莽菇菊菌菜菠菩菱菲萌萍萎蘿營蕭薩落著葛葡董葬蔥葵蒂蒙蒜蒲蒸蓄蓉蓋藍蓬蔑蔓蔗蔚蔬蔽蕉藏藤虎虛蟲虹蝦蟻螞雖蝕蜂蛾蝸蠟蠅蟬蟹蠢血行街衡衣補表衫襯衰"
    "袋袍袖襪被襲裁裂裝裕褲西要覆見觀規視覽覺角解言訂計認討讓訓議訊記講諱訝許論訟諷設訪訣證評詛識詐訴診詞譯試詩誠話誕詢該詳語誤說請諸諾讀課誰調諒談誼謀諜謊"
    "諧謂謎謝謠謹謬谷豆象豪豬貌貝貞負貢財責賢敗賬貨質販貪貧貶購貯貫賤貼貴貸貿費賀賊賈賄賂贓資賦賭賞賜賠賴賺賽贊贈贏赤赫走赴趕起趁超越趨趟足躍跌跑距跟跨跪路"
    "跳踏踢踩蹤身躲車軋軌軒轉輪軟轟輕載較輔輛輩輝輯輸轄轍辛辭辣辨辯辰辱邊遼達遷迅過邁迎運近返還這進遠違連遲追退送適逃選遜透逐遞途通逛逝速造逢連逮逸邏逼遇遍道"
    "遺遙遭遮遵避邀那邦邪郵鄰郁郊郎鄭部郭都配酒酌酥酪酬醬酸釀醉醋醒采釋里重野量金針釣釘鈣鈍鈔鐘鈉鋼鉤欽錢鑽鐵鉛鉚銅鋁銘鏟銀鑄鋪鏈銷鎖鋤鍋鋒錯錫鑼錘錦鍵鋸錳"
    "鎮鏡鐮長門閃閉問闖閏閒間悶閘鬧聞閥閣閱閹闊隊防陽陰陣階阻阿附際陸陳降限院除險陪陵陶陷隅隆隨隱隔障隸難雀雁雄雅集雇雌雕雖雙雜雞離雪零雷霧需震霉霍露霸青靜非"
    "靠面革靴鞋鞍音韻頁頂項順須頑顧頓頒頌預顱領頗頸頰頻顆題額顏願顛顫風飄飛食飢飯飲飾飽飼餌饒餃餅餓餘餡館饋饞首香馬驅駁驢駛駒駐駝駕罵驕駱駭驗駿騎騙騷驟骨高"
    "鬢鬥鬧鬼魂魅魔魚魯鮮鯉鯨鱷鳥雞鳴鴨鴻鵝鶴鷹鹿麥麻黃黎黑默鼓鼠鼻齊齒齡龍龜"
)
_S2T_TABLE = str.maketrans(_S2T_SRC, _S2T_DST)


def to_zh_tw(text: str) -> str:
    """Convert Simplified Chinese text into BF1-style Traditional Chinese."""
    if not text:
        return ""
    out = text
    for src, dst in _S2T_PHRASES:
        if src in out:
            out = out.replace(src, dst)
    return out.translate(_S2T_TABLE)


def _merge_glossary_overlay(base: dict[str, Any], overlay: dict[str, Any]) -> None:
    """Merge an external user/Mod glossary overlay dict into base in place."""
    if not isinstance(overlay, dict):
        return
    if isinstance(overlay.get("boilerplate_fields"), list):
        base.setdefault("boilerplate_fields", []).extend(
            str(x) for x in overlay["boilerplate_fields"] if x
        )
    for map_key in ("classes", "fields", "tokens"):
        ov = overlay.get(map_key)
        if isinstance(ov, dict):
            base.setdefault(map_key, {}).update(ov)
    if isinstance(overlay.get("assets"), dict):
        dst_assets = base.setdefault("assets", {})
        for k, v in overlay["assets"].items():
            if isinstance(v, dict) and k:
                dst_assets[str(k).strip().lower()] = v
    if isinstance(overlay.get("vector_axes"), dict):
        dst_vec = base.setdefault("vector_axes", {})
        for pkey, axes in overlay["vector_axes"].items():
            if isinstance(axes, dict):
                dst_vec.setdefault(pkey, {}).update(axes)
    if isinstance(overlay.get("class_patterns"), list):
        base["class_patterns"] = list(overlay["class_patterns"]) + list(base.get("class_patterns") or [])


@lru_cache(maxsize=1)
def load_glossary() -> dict[str, Any]:
    """Load and cache param_glossary.json plus optional user/Mod *.glossary.json overlays."""
    data: dict[str, Any] = {
        "boilerplate_fields": [],
        "classes": {},
        "class_patterns": [],
        "vector_axes": {},
        "fields": {},
        "tokens": {},
        "assets": {},
    }
    if _GLOSSARY_PATH.exists():
        try:
            raw = json.loads(_GLOSSARY_PATH.read_text(encoding="utf-8"))
            _merge_glossary_overlay(data, raw)
        except Exception:
            pass
    # 1. Optional user overlay alongside built-in glossary
    if _USER_GLOSSARY_PATH.is_file():
        try:
            _merge_glossary_overlay(data, json.loads(_USER_GLOSSARY_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    # 2. Optional Mod-shipped *.glossary.json files in registered extra directories
    for d_str in _EXTRA_GLOSSARY_DIRS:
        try:
            d_path = Path(d_str)
            if not d_path.is_dir():
                continue
            for gf in sorted(d_path.glob("*.glossary.json")):
                try:
                    _merge_glossary_overlay(data, json.loads(gf.read_text(encoding="utf-8")))
                except Exception:
                    continue
        except Exception:
            continue
    data["_boilerplate_set"] = set(data.get("boilerplate_fields") or [])
    return data


def explain_asset_i18n(asset_name: str) -> dict[str, str]:
    """Look up an optional trilingual asset name/description override from user/Mod glossaries."""
    if not asset_name:
        return {"zh": "", "zh_tw": "", "en": "", "desc_zh": "", "desc_tw": "", "desc_en": ""}
    assets = load_glossary().get("assets") or {}
    if not assets:
        return {"zh": "", "zh_tw": "", "en": "", "desc_zh": "", "desc_tw": "", "desc_en": ""}
    low = asset_name.strip().lower().replace("\\", "/")
    leaf = low.rsplit("/", 1)[-1]
    if low in assets:
        return _resolve_i18n_pair(assets[low])
    if leaf in assets:
        return _resolve_i18n_pair(assets[leaf])
    return {"zh": "", "zh_tw": "", "en": "", "desc_zh": "", "desc_tw": "", "desc_en": ""}


def _resolve_i18n_pair(entry: dict[str, Any]) -> dict[str, str]:
    zh = str(entry.get("zh") or "")
    en = str(entry.get("en") or "")
    zh_tw = str(entry.get("zh_tw") or "") or to_zh_tw(zh)
    desc_zh = str(entry.get("desc_zh") or entry.get("desc") or "")
    desc_en = str(entry.get("desc_en") or "")
    desc_tw = str(entry.get("desc_tw") or "") or to_zh_tw(desc_zh)
    return {
        "zh": zh,
        "zh_tw": zh_tw,
        "en": en,
        "desc_zh": desc_zh,
        "desc_tw": desc_tw,
        "desc_en": desc_en,
    }


def is_boilerplate_field(field_path: str) -> bool:
    """Return True if field_path is Frostbite engine/rendering/pin boilerplate."""
    if not field_path:
        return False
    g = load_glossary()
    bp_set: set[str] = g.get("_boilerplate_set", set())
    leaf = field_path.rsplit(".", 1)[-1]
    if field_path in bp_set or leaf in bp_set:
        return True
    if field_path.startswith("Transform.") or ".Transform." in field_path:
        return True
    if leaf.startswith(("DebrisCullDistance", "SoundCullDistance", "EffectCullDistance")):
        return True
    return False


def explain_class_i18n(class_name: str) -> dict[str, str]:
    """Return trilingual {zh, zh_tw, en, desc_zh, desc_tw, desc_en} for an EBX class."""
    g = load_glossary()
    classes = g.get("classes") or {}
    if class_name in classes:
        return _resolve_i18n_pair(classes[class_name])
    low = (class_name or "").lower()
    for pat in g.get("class_patterns") or []:
        sub = str(pat.get("substr") or "").lower()
        if sub and sub in low:
            return _resolve_i18n_pair(pat)
    return {"zh": "", "zh_tw": "", "en": "", "desc_zh": "", "desc_tw": "", "desc_en": ""}


def _explain_transform_field(field_path: str) -> dict[str, Any]:
    axis = field_path.rsplit(".", 1)[-1]
    part = field_path.split(".")[-2] if "." in field_path else ""
    part_map = {
        "right": ("右轴(X)", "Right Axis (X)"),
        "up": ("上轴(Y)", "Up Axis (Y)"),
        "forward": ("前轴(Z)", "Forward Axis (Z)"),
        "trans": ("位置平移", "Translation"),
    }
    p_zh, p_en = part_map.get(part, (part, part))
    zh = f"3D 变换矩阵 · {p_zh}.{axis}"
    en = f"3D Transform · {p_en}.{axis}"
    desc_zh = "引擎空间朝向/坐标矩阵（引擎底层属性，通常无需改动）"
    desc_en = "Engine 3D orientation/position matrix (engine boilerplate; rarely edited)."
    return {
        "zh": zh,
        "zh_tw": to_zh_tw(zh),
        "en": en,
        "desc_zh": desc_zh,
        "desc_tw": to_zh_tw(desc_zh),
        "desc_en": desc_en,
        "is_boilerplate": True,
    }


def _explain_vector_axis_field(field_path: str, is_bp: bool) -> dict[str, Any] | None:
    parts = field_path.split(".")
    if len(parts) < 2:
        return None
    axis = parts[-1].lower()
    if axis not in ("x", "y", "z", "w"):
        return None
    parent = parts[-2]
    g = load_glossary()
    vec_map = g.get("vector_axes") or {}

    # 1. Exact parent vector match (e.g. InitialSpeed.z, WeaponOffset.y, Gravity.y)
    if parent in vec_map and axis in vec_map[parent]:
        res = _resolve_i18n_pair(vec_map[parent][axis])
        res["is_boilerplate"] = is_bp
        return res

    # 2. Substring parent match (e.g. RecoilOffset -> Offset, MaxInitialSpeed -> InitialSpeed)
    parent_low = parent.lower()
    for pkey, axes in vec_map.items():
        if pkey == "__default__":
            continue
        if pkey.lower() in parent_low and axis in axes:
            res = _resolve_i18n_pair(axes[axis])
            res["is_boilerplate"] = is_bp
            return res

    # 3. Generic axis fallback enhanced with parent token translation if available
    default_axes = vec_map.get("__default__") or {}
    if axis in default_axes:
        base = _resolve_i18n_pair(default_axes[axis])
        parent_tok = _token_fallback(parent)
        if parent_tok["zh"]:
            zh = f"{parent_tok['zh']} · {base['zh']}"
            en = f"{parent_tok['en']} · {base['en']}" if parent_tok["en"] else f"{parent} · {base['en']}"
            return {
                "zh": zh,
                "zh_tw": to_zh_tw(zh),
                "en": en,
                "desc_zh": base["desc_zh"],
                "desc_tw": base["desc_tw"],
                "desc_en": base["desc_en"],
                "is_boilerplate": is_bp,
            }
        base["is_boilerplate"] = is_bp
        return base
    return None


def _token_fallback(leaf: str) -> dict[str, str]:
    g = load_glossary()
    tok_map = g.get("tokens") or {}
    tokens = [t.lower() for t in re.findall(r"[A-Z]+(?=[A-Z][a-z]|$)|[A-Z]?[a-z]+|\d+", leaf)]
    zh_parts: list[str] = []
    en_parts: list[str] = []
    matched = 0
    for t in tokens:
        if t in tok_map:
            matched += 1
            z_tok, e_tok = tok_map[t][0], tok_map[t][1]
            if not zh_parts or zh_parts[-1] != z_tok:
                zh_parts.append(z_tok)
            en_parts.append(e_tok)
        elif t.isdigit():
            zh_parts.append(t)
            en_parts.append(t)
    if matched >= 1 and matched >= max(1, len(tokens) // 2):
        zh = "".join(zh_parts)
        en = " ".join(en_parts)
        return {
            "zh": zh,
            "zh_tw": to_zh_tw(zh),
            "en": en,
            "desc_zh": "",
            "desc_tw": "",
            "desc_en": "",
        }
    return {"zh": "", "zh_tw": "", "en": "", "desc_zh": "", "desc_tw": "", "desc_en": ""}


def explain_field_i18n(field_path: str) -> dict[str, Any]:
    """Return trilingual {zh, zh_tw, en, desc_zh, desc_tw, desc_en, is_boilerplate} for an EBX scalar field."""
    is_bp = is_boilerplate_field(field_path)
    if field_path.startswith("Transform.") or ".Transform." in field_path:
        return _explain_transform_field(field_path)

    g = load_glossary()
    fields = g.get("fields") or {}
    leaf = field_path.rsplit(".", 1)[-1]

    if field_path in fields:
        res = _resolve_i18n_pair(fields[field_path])
        res["is_boilerplate"] = is_bp
        return res
    if leaf in fields:
        res = _resolve_i18n_pair(fields[leaf])
        res["is_boilerplate"] = is_bp
        return res

    # Prefix match for cull distance variants (e.g. DebrisCullDistanceHigh)
    for prefix in ("DebrisCullDistance", "SoundCullDistance", "EffectCullDistance"):
        if leaf.startswith(prefix) and prefix in fields:
            res = _resolve_i18n_pair(fields[prefix])
            suffix = leaf[len(prefix):]
            if suffix:
                lvl_zh = {"Low": "低画质", "Medium": "中画质", "High": "高画质", "Ultra": "极高画质"}.get(suffix, suffix)
                res["zh"] = f"{res['zh']} ({lvl_zh})"
                res["zh_tw"] = to_zh_tw(res["zh"])
                res["en"] = f"{res['en']} ({suffix})"
            res["is_boilerplate"] = True
            return res

    # Contextual vector axis (.x / .y / .z / .w)
    vec = _explain_vector_axis_field(field_path, is_bp)
    if vec is not None:
        return vec

    # CamelCase token fallback
    tok = _token_fallback(leaf)
    tok["is_boilerplate"] = is_bp
    return tok
