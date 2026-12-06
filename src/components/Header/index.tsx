import BrandMark from '@/components/BrandMark';
import styles from './index.module.less';

interface HeaderProps {
  children?: React.ReactNode;
  hide?: boolean;
}

function Header(props: HeaderProps) {
  const { children, hide } = props;

  if (hide) return null;

  return (
    <header className={styles.header}>
      <div className={styles.brand}>
        <BrandMark size={26} />
        <span className={styles.brandText}>产品客服助手</span>
      </div>
      {children}
    </header>
  );
}

export default Header;
