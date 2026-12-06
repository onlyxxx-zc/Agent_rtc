import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { IconClose, IconDelete, IconExclamationCircle } from '@arco-design/web-react/icon';
import styles from './index.module.less';

export interface ConfirmModalProps {
  visible: boolean;
  title: string;
  description: string;
  confirmText?: string;
  cancelText?: string;
  tone?: 'danger' | 'warning';
  onConfirm: () => Promise<void> | void;
  onCancel: () => void;
}

export default function ConfirmModal({
  visible,
  title,
  description,
  confirmText = '确定',
  cancelText = '取消',
  tone = 'warning',
  onConfirm,
  onCancel,
}: ConfirmModalProps) {
  const [submitting, setSubmitting] = useState(false);

  useEffect(() => {
    if (!visible) {
      setSubmitting(false);
      return undefined;
    }
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !submitting) {
        event.preventDefault();
        onCancel();
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [visible, submitting, onCancel]);

  if (!visible) return null;

  const handleConfirm = async () => {
    if (submitting) return;
    setSubmitting(true);
    try {
      await onConfirm();
    } finally {
      setSubmitting(false);
    }
  };

  return createPortal(
    <div
      className={styles.backdrop}
      role="presentation"
      onClick={() => {
        if (!submitting) onCancel();
      }}
    >
      <div
        className={styles.dialog}
        role="dialog"
        aria-modal="true"
        aria-labelledby="confirm-modal-title"
        aria-describedby="confirm-modal-desc"
        onClick={(event) => event.stopPropagation()}
      >
        <div className={styles.header}>
          <div
            className={`${styles.iconBadge} ${
              tone === 'danger' ? styles.dangerBadge : styles.warnBadge
            }`}
          >
            {tone === 'danger' ? <IconDelete /> : <IconExclamationCircle />}
          </div>
          <button
            type="button"
            className={styles.closeBtn}
            aria-label="关闭弹窗"
            disabled={submitting}
            onClick={onCancel}
          >
            <IconClose />
          </button>
        </div>

        <h2 id="confirm-modal-title" className={styles.title}>
          {title}
        </h2>
        <p id="confirm-modal-desc" className={styles.description}>
          {description}
        </p>

        <div className={styles.footer}>
          <button
            type="button"
            className={styles.cancelBtn}
            disabled={submitting}
            onClick={onCancel}
          >
            {cancelText}
          </button>
          <button
            type="button"
            className={`${styles.confirmBtn} ${
              tone === 'danger' ? styles.dangerBtn : styles.primaryBtn
            }`}
            disabled={submitting}
            onClick={() => {
              void handleConfirm();
            }}
          >
            {submitting ? '处理中…' : confirmText}
          </button>
        </div>
      </div>
    </div>,
    document.body
  );
}
