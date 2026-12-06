(function (global) {
  const { defineComponent, ref, onMounted } = Vue;

  global.LabPanel = defineComponent({
    template: `
      <div class="panel-page">
        <h2 style="margin-top:0">色样比对实验室</h2>
        <p class="lot-meta">ΔE 须在容差内方可锁定配方；试磨批次不得标可售色号。</p>
        <div class="panel-grid">
          <div class="panel-card">
            <h3>色样比对</h3>
            <div class="field"><label>批次 ID</label><input v-model.number="sw.lot_id" type="number" /></div>
            <div class="field"><label>目标 L/a/b</label>
              <motion-input-triple v-model="sw.target" />
            </div>
            <div class="field"><label>实测 L/a/b</label>
              <motion-input-triple v-model="sw.measured" />
            </div>
            <button class="btn primary" @click="compare">提交比对</button>
            <p v-if="compareResult" class="lot-meta">ΔE {{ compareResult.delta_e?.toFixed(2) }} · {{ compareResult.approved ? '通过' : '未通过' }}</p>
          </div>
          <div class="panel-card">
            <h3>配方锁定</h3>
            <div class="field"><label>批次 ID</label><input v-model.number="lockId" type="number" /></div>
            <button class="btn primary" @click="lock">锁定配方</button>
          </div>
          <div class="panel-card">
            <h3>同笔对齐闸（湿重 / 溶剂减重）</h3>
            <p class="lot-meta">色样比对只能使用湿重与溶剂已同笔对齐的缸；未对齐批次提交比对会被服务端拒绝。</p>
            <div class="field"><label>批次 ID</label><input v-model.number="alignLotId" type="number" /></div>
            <button class="btn" @click="checkAlign">查询该缸对齐状态</button>
            <div v-if="align" style="margin-top:0.5rem">
              <span class="tag" :class="align.status === 'aligned' ? 'ok' : (align.status === 'gap' ? 'warn' : '')">
                {{ align.status === 'aligned' ? '已对齐，可比对' : (align.status === 'gap' ? '未对齐，禁止比对' : '暂无投料笔') }}
              </span>
              <table class="table-mini" style="margin-top:6px">
                <tr><td>湿重行</td><td>{{ align.wet_row ? '#' + align.wet_row.id + ' · ' + align.wet_row.amount_g + 'g' : '缺失' }}</td></tr>
                <tr><td>溶剂行</td><td>{{ align.solvent_row ? '#' + align.solvent_row.id + ' · ' + align.solvent_row.amount_g + 'g' : '未扣' }}</td></tr>
              </table>
              <p class="lot-meta">{{ align.reason }}</p>
            </div>
          </div>
          <div class="panel-card">
            <h3>参照色相库</h3>
            <table class="table-mini">
              <tr v-for="p in palette" :key="p.name">
                <td>{{ p.name }}</td>
                <td>{{ p.l }} / {{ p.a }} / {{ p.b }}</td>
              </tr>
            </table>
          </div>
        </div>
        <p v-if="message" class="error-banner" style="margin-top:1rem">{{ message }}</p>
      </div>
    `,
    components: {
      MotionInputTriple: {
        props: ["modelValue"],
        emits: ["update:modelValue"],
        template: `
          <div style="display:flex;gap:6px">
            <input type="number" step="0.1" :value="modelValue.l" @input="patch('l', $event.target.value)" />
            <input type="number" step="0.1" :value="modelValue.a" @input="patch('a', $event.target.value)" />
            <input type="number" step="0.1" :value="modelValue.b" @input="patch('b', $event.target.value)" />
          </div>
        `,
        methods: {
          patch(key, val) {
            const next = Object.assign({}, this.modelValue, { [key]: parseFloat(val) });
            this.$emit("update:modelValue", next);
          },
        },
      },
    },
    setup() {
      const sw = ref({
        lot_id: 2,
        target: { l: 38, a: 32, b: -28 },
        measured: { l: 39, a: 30, b: -26 },
      });
      const lockId = ref(2);
      const alignLotId = ref(1);
      const align = ref(null);
      const palette = ref([]);
      const message = ref("");
      const compareResult = ref(null);

      async function loadPalette() {
        const data = await InkApi.palette();
        palette.value = data.references || [];
      }

      async function checkAlign() {
        message.value = "";
        try {
          align.value = await InkApi.penAlignment(alignLotId.value);
        } catch (e) {
          align.value = null;
          message.value = e.message;
        }
      }

      async function compare() {
        message.value = "";
        try {
          const body = {
            lot_id: sw.value.lot_id,
            target_l: sw.value.target.l,
            target_a: sw.value.target.a,
            target_b: sw.value.target.b,
            measured_l: sw.value.measured.l,
            measured_a: sw.value.measured.a,
            measured_b: sw.value.measured.b,
          };
          compareResult.value = await InkApi.compareSwatch(body);
        } catch (e) {
          message.value = e.message;
        }
      }

      async function lock() {
        try {
          await InkApi.lockFormula(lockId.value);
          message.value = "批次 " + lockId.value + " 配方已锁定";
        } catch (e) {
          message.value = e.message;
        }
      }

      onMounted(loadPalette);
      return { sw, lockId, alignLotId, align, palette, compare, lock, message, compareResult, checkAlign };
    },
  });
})(window);