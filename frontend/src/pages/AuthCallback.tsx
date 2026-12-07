import { consumeLoginRedirect } from '@/lib/loginRedirect';
import { useAuth } from '@chainlit-ng/react-client';
import { useEffect } from 'react';
import { useNavigate } from 'react-router-dom';

export default function AuthCallback() {
  const { user, setUserFromAPI } = useAuth();
  const navigate = useNavigate();

  // Fetch user in cookie-based oauth.
  useEffect(() => {
    if (!user) setUserFromAPI();
  }, []);

  useEffect(() => {
    if (user) {
      navigate(consumeLoginRedirect());
    }
  }, [user]);

  return null;
}
