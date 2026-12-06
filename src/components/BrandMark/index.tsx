import aiAssistantAvatar from '@/assets/img/aiAssistantAvatar.jpg';
import styles from './index.module.less';

interface BrandMarkProps {
  size?: number;
  variant?: 'solid' | 'soft';
  className?: string;
}

export default function BrandMark({ size = 32, variant = 'solid', className }: BrandMarkProps) {
  return (
    <span
      className={`${styles.avatarWrap} ${variant === 'soft' ? styles.soft : styles.solid} ${
        className || ''
      }`}
      style={{ width: size, height: size }}
    >
      <img src={aiAssistantAvatar} alt="产品客服助手头像" className={styles.avatarImg} />
    </span>
  );
}
