import { Form, Input, message, Modal, Select } from 'antd'
import type { WatchlistItem } from '@ai-invest/shared'

import { useUpdateWatchlistItem } from '@/hooks/useWatchlistGroups'

import { apiErrorMessage } from '@/utils/errorMessage'

// 与后端 app/schemas/user.py 的 MAX_WATCHLIST_* 保持一致
const MAX_TAGS = 10
const MAX_TAG_LENGTH = 50
const MAX_NOTE_LENGTH = 2000

interface WatchlistItemFormModalProps {
  item: WatchlistItem
  onClose: () => void
}

interface FormValues {
  note?: string
  tags?: string[]
}

/** 编辑单只自选股的备注与标签；提交为覆盖式写，清空即删除。 */
export function WatchlistItemFormModal({ item, onClose }: WatchlistItemFormModalProps) {
  const [form] = Form.useForm<FormValues>()
  const updateItem = useUpdateWatchlistItem()

  const submit = async (values: FormValues) => {
    const tags = (values.tags ?? []).map((tag) => tag.trim()).filter(Boolean)
    try {
      await updateItem.mutateAsync({
        itemId: item.id,
        data: {
          note: values.note?.trim() || null,
          tags: tags.length > 0 ? tags : null,
        },
      })
      message.success('已保存')
      onClose()
    } catch (err) {
      message.error(apiErrorMessage(err, '保存失败'))
    }
  }

  return (
    <Modal
      title={`编辑 ${item.name ?? item.code}`}
      open
      onCancel={onClose}
      onOk={() => form.submit()}
      okText="保存"
      cancelText="取消"
      confirmLoading={updateItem.isPending}
    >
      <Form
        form={form}
        layout="vertical"
        initialValues={{ note: item.note ?? '', tags: item.tags }}
        onFinish={submit}
      >
        <Form.Item
          name="note"
          label="备注"
          rules={[{ max: MAX_NOTE_LENGTH, message: `备注不超过 ${MAX_NOTE_LENGTH} 个字符` }]}
        >
          <Input.TextArea
            rows={4}
            maxLength={MAX_NOTE_LENGTH}
            showCount
            placeholder="如：龙头，等待放量突破；止损位 xx"
          />
        </Form.Item>
        <Form.Item
          name="tags"
          label="标签"
          extra="输入后回车添加，最多 10 个，单个不超过 50 字符"
          rules={[
            { type: 'array', max: MAX_TAGS, message: `标签最多 ${MAX_TAGS} 个` },
            {
              validator: (_, value?: string[]) =>
                value?.some((tag) => tag.trim().length > MAX_TAG_LENGTH)
                  ? Promise.reject(new Error(`单个标签不超过 ${MAX_TAG_LENGTH} 字符`))
                  : Promise.resolve(),
            },
          ]}
        >
          <Select mode="tags" tokenSeparators={[',', '，']} placeholder="如：龙头 / 季报博弈" />
        </Form.Item>
      </Form>
    </Modal>
  )
}
