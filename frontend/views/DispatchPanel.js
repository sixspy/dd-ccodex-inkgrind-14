(function (global) {
  const { defineComponent, ref, onMounted } = Vue;

  global.DispatchPanel = defineComponent({
    template: `
      <div class="panel-page">
        <h2 style="margin-top:0">可调度队列</h2>
        <p class="lot-meta">
          仅可调度栏批次出现在此；<strong>投料湿重与溶剂减重未同笔对齐的批次一律不收</strong>
          （服务端过滤）；试磨批次禁止标可售色号。
        </p>
        <div v-if="blocked.length" class="error-banner" style="margin-bottom:0.75rem">
          已拦截未对齐批次：
          <span v-for="b in blocked" :key="b.lot_id">{{ b.lot_code }}（{{ b.pen_key }}）；</span>
          请到「分散釜」影子对账袋补齐升正后再入队。
        </div>
        <table class="table-mini panel-card" style="display:block;overflow:auto">
          <thead>
            <tr><th>批号</th><th>色相</th><th>同笔对齐</th><th>标签</th><th>优先级</th><th>操作</th></tr>
          </thead>
          <tbody>
            <tr v-for="row in queue" :key="row.lot_id">
              <td>{{ row.lot_code }}</td>
              <td>{{ row.hue_name }}</td>
              <td>
                <span class="tag" :class="penTagClass(row.pen_status)">
                  {{ penLabel(row.pen_status) }}
                </span>
              </td>
              <td>{{ row.label }}</td>
              <td>{{ row.priority }}</td>
              <td>
                <button class="btn" v-if="!row.trial_batch" @click="markSale(row)">标可售色号</button>
                <span v-else class="lot-meta">试磨</span>
              </td>
            </tr>
          </tbody>
        </table>
        <p v-if="!queue.length" class="empty-hint">暂无调度项</p>
        <p v-if="message" class="error-banner">{{ message }}</p>
      </div>
    `,
    setup() {
      const queue = ref([]);
      const blocked = ref([]);
      const message = ref("");

      function penLabel(status) {
        if (status === "aligned") return "已对齐";
        if (status === "gap") return "未对齐";
        return "无投料笔";
      }
      function penTagClass(status) {
        if (status === "aligned") return "ok";
        if (status === "gap") return "warn";
        return "";
      }

      async function load() {
        const data = await InkApi.dispatchQueue();
        queue.value = data.queue || [];
        blocked.value = data.blocked_unaligned || [];
      }

      async function markSale(row) {
        const code = prompt("可售色号", "IG-" + row.hue_name);
        if (!code) return;
        message.value = "";
        try {
          await InkApi.markRetail({
            lot_id: row.lot_id,
            sale_color_code: code,
            mark_retail: true,
          });
          message.value = row.lot_code + " 已标记 " + code;
          await load();
        } catch (e) {
          message.value = e.message;
        }
      }

      onMounted(load);
      return { queue, blocked, message, markSale, penLabel, penTagClass };
    },
  });
})(window);
