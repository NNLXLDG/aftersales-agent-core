---
name: return
description: 无理由退货：不想要、买错、重复购买等非质量原因。
triggers: [无理由退货, 无理由, 不想要, 买错, 改主意, 重复购买, 不合适, 七天无理由, 退货]
required: [sealed_state, return_reason]
fields:
  sealed_state:
    type: enum
    label: 是否拆封
    values: [已拆封, 未拆封]
    question: 请确认商品是否已拆封？
  return_reason:
    type: text
    label: 退货原因
    max_length: 500
    question: 请说明退货原因。
---
# 无理由退货

## 必填字段

- `sealed_state`：是否拆封，只能是「已拆封」或「未拆封」。
- `return_reason`：退货原因，由买家说明，不得编造。

## 办理步骤

1. 读取当前用户自己的订单，确认商品品类、下单日期和签收日期。
2. 缺少拆封状态或退货原因时只追问缺失项。
3. 按品类、售后类型（return）和**下单日期**匹配条款版本；退货时限按**签收日期**计算。
4. 材料齐全后提交结构化提案，由服务端生成草稿并等待买家确认。
5. 已拆封或超期只标注风险交客服复核，不直接拒单；没有适用条款时转人工。

## 禁止事项

- 不承诺“一定退款”“立即到账”，不替客服作审核结论。
- 不索要与售后无关的敏感信息。
