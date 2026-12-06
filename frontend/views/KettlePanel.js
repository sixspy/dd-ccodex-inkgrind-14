(function (global) {
  const { defineComponent, ref, computed, onMounted } = Vue;

  global.KettlePanel = defineComponent({
    template: `
      <div class="panel-page">
        <h2 style="margin-top:0">分散釜与投料 · 湿重/溶剂同笔对齐</h2>
        <p class="lot-meta">
          铁律：投料湿重与溶剂减重须<strong>同笔</strong>对齐。甲路径把两边收进同一数据库事务，
          差额不为零则正式两边分录都不增；乙路径把未对齐的一对只进影子对账袋，补齐至差额 0 后原子升正。
          粘度波动不能用来解释溶剂为什么没扣。
        </p>
        <div class="panel-grid">
          <div class="panel-card" v-for="k in kettles" :key="k.kettle_no">
            <h3>{{ k.label }}（{{ k.kettle_no }}）</h3>
            <div class="tag-row">
              <span class="tag" :class="k.aligned ? 'ok' : 'warn'">对中 {{ k.aligned ? '是' : '否' }}</span>
              <span class="tag" :class="k.solvent_valve_ok ? 'ok' : 'warn'">溶剂阀</span>
              <span class="tag" :class="k.wash_complete ? 'ok' : 'warn'">清洗</span>
              <span class="tag" :class="k.channel_a_open ? 'ok' : 'warn'">A路{{ k.channel_a_open ? '空' : '占' }}</span>
              <span class="tag" :class="k.channel_b_open ? 'ok' : 'warn'">B路{{ k.channel_b_open ? '空' : '占' }}</span>
            </div>
            <p class="lot-meta">占用批次 {{ k.occupied_lot_id || '空闲' }}</p>
            <div class="field">
              <label>批次 ID（一号釜琥珀金 = 1）</label>
              <input v-model.number="feed.lot_id" type="number" />
            </div>
            <div class="field">
              <label>通道</label>
              <select v-model="feed.channel">
                <option value="A">A 路</option>
                <option value="B">B 路</option>
              </select>
            </div>
            <div class="field">
              <label>笔号 pen_key（留空自动生成；两人改同一笔必须填同一笔号）</label>
              <input v-model="feed.pen_key" placeholder="PEN-F14-..." />
            </div>
            <div class="field">
              <label>湿重 g（湿重分录，增加）</label>
              <input v-model.number="feed.wet_weight_g" type="number" step="0.1" />
            </div>
            <div class="field">
              <label>溶剂减重 g（溶剂分录，扣减）</label>
              <input v-model.number="feed.solvent_reduction_g" type="number" step="0.1" />
            </div>
            <p class="lot-meta" :class="alignedNow ? 'align-ok' : 'align-gap'">
              同笔差额（湿重 − 溶剂）= {{ deltaText }} g；
              {{ alignedNow ? '差额为 0，两边可同事务落正' : '差额非 0：甲路径将整笔拒绝，乙路径只进影子袋' }}
            </p>
            <div class="field">
              <label>过账路径（正确性口径不可混用）</label>
              <select v-model="feed.mode">
                <option value="jia">甲 · 严格同笔事务（差额非零 → 422，正式两边不增）</option>
                <option value="yi">乙 · 影子对账袋（未对齐先暂存，对齐后原子升正）</option>
              </select>
            </div>
            <button class="btn primary" @click="submitFeed(k.kettle_no)">登记投料（同笔）</button>
            <button class="btn" style="margin-left:6px" @click="completeWash(k.kettle_no)">标记清洗完成</button>
          </div>
        </div>

        <div class="panel-card" style="margin-top:1rem">
          <h3>影子对账袋（乙路径）</h3>
          <p class="lot-meta">
            未对齐的湿重与溶剂只停在袋中，正式湿重行/溶剂行都不增；点「补齐并原子升正」把差额清零，
            系统在一个事务内一次写入正式笔头与湿/溶剂两条分录。
          </p>
          <table class="table-mini" style="display:block;overflow:auto">
            <thead>
              <tr><th>笔号</th><th>釜</th><th>批次</th><th>通道</th><th>湿重 g</th><th>溶剂减重 g</th><th>差额 g</th><th>状态</th><th>操作</th></tr>
            </thead>
            <tbody>
              <tr v-for="s in shadow" :key="s.id">
                <td>{{ s.pen_key }}</td>
                <td>{{ s.kettle_no }}</td>
                <td>{{ s.lot_id }}</td>
                <td>{{ s.channel }}</td>
                <td>{{ s.wet_weight_g == null ? '—' : s.wet_weight_g }}</td>
                <td>{{ s.solvent_reduction_g == null ? '—' : s.solvent_reduction_g }}</td>
                <td :class="Number(s.gap_delta_g) === 0 ? 'align-ok' : 'align-gap'">{{ s.gap_delta_g }}</td>
                <td>
                  <span class="tag" :class="s.status === 'promoted' ? 'ok' : 'warn'">
                    {{ s.status === 'promoted' ? '已升正' : '影子待对齐' }}
                  </span>
                </td>
                <td>
                  <button class="btn" v-if="s.status === 'shadow'" @click="promote(s)">补齐并原子升正</button>
                  <span v-else class="lot-meta">已正式过账</span>
                </td>
              </tr>
            </tbody>
          </table>
          <p v-if="!shadow.length" class="empty-hint">影子对账袋为空</p>
          <button class="btn" style="margin-top:8px" @click="loadShadow">刷新影子袋</button>
        </div>

        <p v-if="message" class="error-banner" style="margin-top:1rem">{{ message }}</p>
        <p v-if="okMessage" class="ok-banner" style="margin-top:1rem">{{ okMessage }}</p>
      </div>
    `,
    setup() {
      const kettles = ref([]);
      const shadow = ref([]);
      const message = ref("");
      const okMessage = ref("");
      const feed = ref({
        lot_id: 1,
        channel: "A",
        pen_key: "",
        wet_weight_g: 100,
        solvent_reduction_g: 100,
        same_pen_aligned: true,
        mode: "jia",
      });

      const delta = computed(() => {
        const w = Number(feed.value.wet_weight_g) || 0;
        const s = Number(feed.value.solvent_reduction_g) || 0;
        return Math.round((w - s) * 1e6) / 1e6;
      });
      const deltaText = computed(() => String(delta.value));
      const alignedNow = computed(
        () => Math.abs(delta.value) < 1e-6 && Number(feed.value.wet_weight_g) > 0
      );

      async function load() {
        try {
          const data = await InkApi.kettles();
          kettles.value = data.kettles || [];
        } catch (e) {
          message.value = e.message;
        }
      }

      async function loadShadow() {
        try {
          const data = await InkApi.shadowBag();
          shadow.value = data.shadow || [];
        } catch (e) {
          message.value = e.message;
        }
      }

      async function submitFeed(kettleNo) {
        message.value = "";
        okMessage.value = "";
        const payload = Object.assign({}, feed.value);
        if (!payload.pen_key || !String(payload.pen_key).trim()) delete payload.pen_key;
        try {
          const res = await InkApi.feed(kettleNo, payload);
          if (res.mode === "yi" && res.status === "shadow") {
            okMessage.value =
              "釜 " + kettleNo + "：未对齐笔已进影子对账袋（差额 " + res.gap_delta_g +
              "g），正式湿重/溶剂分录均未增；请在下方影子袋补齐升正。";
          } else {
            const pen = res.pen || {};
            const legs = (pen.legs || []).map((l) => l.leg + "=" + l.amount_g + "g").join(" / ");
            okMessage.value =
              "釜 " + kettleNo + " 同笔已落正 " + (pen.pen_key || "") +
              "：湿重行与溶剂行同一事务过账（" + legs + "）。";
          }
          await load();
          await loadShadow();
        } catch (e) {
          message.value = e.message;
        }
      }

      async function promote(s) {
        message.value = "";
        okMessage.value = "";
        const suggested = s.wet_weight_g == null ? 0 : s.wet_weight_g;
        const input = window.prompt(
          "笔 " + s.pen_key + "：输入对齐后的溶剂减重 g（须与湿重 " +
          s.wet_weight_g + "g 差额为 0；少一克也会被拒绝）",
          String(suggested)
        );
        if (input === null) return;
        const solvent = parseFloat(input);
        if (Number.isNaN(solvent) || solvent < 0) {
          message.value = "溶剂减重数值无效：" + input;
          return;
        }
        try {
          const res = await InkApi.promotePen(s.pen_key, {
            wet_weight_g: s.wet_weight_g,
            solvent_reduction_g: solvent,
          });
          const pen = res.pen || {};
          const legs = (pen.legs || []).map((l) => l.leg + "=" + l.amount_g + "g").join(" / ");
          okMessage.value = "笔 " + s.pen_key + " 已原子升正（" + legs + "），看板同步显示已对齐。";
          await loadShadow();
          await load();
        } catch (e) {
          message.value = e.message;
          await loadShadow();
        }
      }

      async function completeWash(kettleNo) {
        message.value = "";
        okMessage.value = "";
        try {
          await InkApi.washComplete(kettleNo);
          okMessage.value = "釜 " + kettleNo + " 清洗完成";
          await load();
        } catch (e) {
          message.value = e.message;
        }
      }

      onMounted(() => {
        load();
        loadShadow();
      });

      return {
        kettles,
        shadow,
        feed,
        message,
        okMessage,
        delta,
        deltaText,
        alignedNow,
        submitFeed,
        promote,
        completeWash,
        loadShadow,
      };
    },
  });
})(window);
