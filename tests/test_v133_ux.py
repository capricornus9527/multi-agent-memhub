"""V1.3.3 新用户体验，执行真实控件事件及隔离 HTTP 查询。"""
import json
import unittest

from tests.test_wave6_cockpit import APP, cockpit_script
from tests.test_web_and_platforms import WebCase


class NewUserTests(unittest.TestCase):
    def test_sidebar_routing_uses_platform_health_and_pending_proposals(self):
        result = cockpit_script("""
            const result = [];
            Object.hasOwn = (o,k) => Object.prototype.hasOwnProperty.call(o,k);
            refreshPlatforms = stewardAction = async () => true;
            let target = '';
            $('stewardPending').scrollIntoView = () => { target = 'pending'; };
            $('stewardPanel').scrollIntoView = () => { target = 'overview'; };
            async function check(status, proposals, conflicts) {
              target = '';
              state.page = 'projects';
              state.overview = {memories:1, scopes:[{scope:'demo'}], conflicts};
              platformSnapshot = {platforms:{codex:{root:'demo', root_status:'registered', health:{status}}}};
              renderPlatformOverview();
              renderStewardNotices({proposals:[], recent:[], external_proposals:proposals});
              await $('sidebarStatusBtn').onclick();
              result.push([$('sidebarStats').textContent, state.page, target]);
            }
            (async () => {
              await check('missing', [], 0);
              await check('configured', [], 0);
              await check('configured', [{}], 0);
              await check('missing', [], 1);
            })();
        """)
        self.assertEqual(result[0], ["待完成接入 · 1 条记忆", "platforms", ""])
        self.assertEqual(result[1][1:], ["steward", "overview"])
        self.assertIn("待确认", result[2][0])
        self.assertEqual([row[1:] for row in result[2:]], [["steward", "pending"]] * 2)

    def test_dreaming_controls_follow_switch(self):
        result = cockpit_script("""
            renderModels = () => {};
            const result = [false,true].map(enabled => [false,true].map(paused => {
              renderStewardGroups({builtin:{timeline:{}, dreaming:{enabled,progress:{paused}},
                live_brief_sync:{hosts:[]}}, custom_patrols:[]});
              return nodeText($('builtinCards').children[1]);
            }));
        """)
        for disabled in result[0]:
            self.assertNotIn("暂停", disabled)
            self.assertNotIn("继续深度回顾", disabled)
        self.assertIn("暂停深度回顾", result[1][0])
        self.assertIn("继续深度回顾", result[1][1])

    def test_filter_guide_and_desktop_settings(self):
        result = cockpit_script("""
            state.overview.actors = ['human'];
            state.overview.memories = 1;
            populateScopeControls();
            renderOnboardingGuide();
            renderArchiveList($('homeRecent'), [], false);
            renderArchiveList($('archiveResults'), [], true);
            const opt = $('memActor').children[1];
            state.uiPrefs.revision = 'ok';
            const result = {actor:[opt.value, opt.textContent], done:$('obMemoryDone').hidden,
              sub:PAGE_META.platforms.sub, home:nodeText($('homeRecent')), search:nodeText($('archiveResults')),
              settings:[false,true].map(available => {
                renderTrayStartup({available, enabled:false});
                return [$('closeAction').disabled, $('trayStartup').disabled, $('desktopOnly').hidden];
              })};
        """)
        self.assertEqual(result["actor"], ["human", "手动记录"])
        self.assertIs(result["done"], False)
        self.assertTrue(result["sub"])
        self.assertIn("还没有记录，点右上角「随手记一句」试试", result["home"])
        self.assertIn("暂无符合条件", result["search"])
        self.assertEqual(result["settings"], [[True, True, False], [False, False, True]])

    def test_tool_tile_and_archive_layout(self):
        html = APP.with_name("index.html").read_text(encoding="utf-8")
        css = APP.with_suffix(".css").read_text(encoding="utf-8")
        self.assertRegex(css, r"\.tool-tile small\s*\{[^}]*flex-shrink:\s*0")
        self.assertRegex(html, r'class="archive-dates"[^>]*>\s*'
                               r'<label>活动开始日期<input name="date_from" type="date"></label>\s*'
                               r'<label>活动结束日期<input name="date_to" type="date"></label>')
        self.assertRegex(html, r'id="obGoQuickAdd"[^>]*>随手记一句<')
        general = html.split("<h2>常规设置</h2>")[1].split("</article>")[0]
        for label in ("窗口关闭行为", "开机静默启动到托盘", "桌面安装版"):
            self.assertIn(label, general)


class HabitCopyTests(WebCase):
    def test_shareable_preferences_only_and_revalidate_before_copy(self):
        self.start()
        path = "/api/user-card?habits=1"
        self.hub.record("global", "preference", "私有", "私有内容", slot="private", visibility="private")
        self.hub.record("global", "preference", "口令", "口令内容", slot="prompt.test")
        self.hub.record("项目", "preference", "本项目", "项目内容", slot="local")
        empty = self.api(path)
        self.assertFalse(empty["items"])
        self.hub.record("global", "preference", "回复方式", "请用中文 demo@example.org", slot="language")
        pack = self.api(path)
        self.assertFalse(self.api("/api/user-card")["items"])
        self.assertEqual([row["slot"] for row in pack["items"]], ["language"])
        self.assertIn("请用中文", pack["markdown"])
        self.assertNotIn("demo@example.org", json.dumps(pack))
        result = cockpit_script("""
            const result = {copies:[], paths:[]};
            const [empty, pack] = %s;
            let fresh = pack;
            api = async path => { result.paths.push(path); return fresh; };
            copyText = text => result.copies.push(text);
            showToast = () => {};
            (async () => {
              renderHabitCopy(empty);
              const button = $('copyUserCardQuick');
              result.before = button.disabled;
              renderHabitCopy(pack);
              result.after = button.disabled;
              await button.onclick();
              fresh = empty;
              await button.onclick();
            })();
        """ % json.dumps([empty, pack]))
        self.assertEqual((result["before"], result["after"]), (True, False))
        self.assertEqual(result["paths"], [path, path])
        self.assertEqual(result["copies"], [pack["markdown"]])
