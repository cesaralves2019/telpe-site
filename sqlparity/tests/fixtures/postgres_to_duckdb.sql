CREATE VIEW public.active_users AS
SELECT id, email, created_at::date AS signup_day, (now() - last_seen) < interval '30 days' AS active,
       string_agg(role, ', ' ORDER BY role) AS roles
FROM public.users u JOIN public.user_roles r ON r.user_id = u.id
GROUP BY id, email, created_at, last_seen;
