import userAvatarImg from '@/assets/img/userAvatar.png';
import styles from './index.module.less';

interface UserAvatarProps {
  size?: number;
  className?: string;
}

export default function UserAvatar({ size = 36, className }: UserAvatarProps) {
  return (
    <span
      className={`${styles.avatarWrap} ${className || ''}`}
      style={{ width: size, height: size }}
    >
      <img src={userAvatarImg} alt="用户头像" className={styles.avatarImg} />
    </span>
  );
}
