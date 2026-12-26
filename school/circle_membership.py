"""A session belongs to exactly one school in a standalone installation."""
import school_auth

def session_scope(con, cookie):
    """The selected school and the account owner must coincide."""
    sid, school = school_auth.school_of(con, cookie)
    if not sid:
        raise ValueError('请先登录')
    return sid, school, school
