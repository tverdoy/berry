//! Роли участников workspace и видимость проектов.

use std::cmp::Ordering;
use std::fmt;
use std::str::FromStr;

use berry_core::{AppError, Result};
use serde::{Deserialize, Serialize};

/// Роль участника workspace с иерархическим рангом (`Owner(3) > Admin(2) > Member(1) > Viewer(0)`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Role {
    /// Владелец workspace (максимальные права, включая удаление workspace и назначение владельцев).
    Owner,
    /// Администратор workspace (управление проектами, участниками, приглашениями и настройками).
    Admin,
    /// Участник workspace (работа с задачами, агентами, воркфлоу и артефактами).
    Member,
    /// Наблюдатель workspace (доступ только на чтение и собственные уведомления).
    Viewer,
}

impl Role {
    /// Все поддерживаемые роли workspace в порядке убывания ранга.
    pub const ALL: [Self; 4] = [Self::Owner, Self::Admin, Self::Member, Self::Viewer];

    /// Числовой ранг роли: `Owner = 3`, `Admin = 2`, `Member = 1`, `Viewer = 0`.
    pub const fn rank(self) -> u8 {
        match self {
            Self::Owner => 3,
            Self::Admin => 2,
            Self::Member => 1,
            Self::Viewer => 0,
        }
    }

    /// Каноническое строковое представление роли для PostgreSQL и API.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Owner => "owner",
            Self::Admin => "admin",
            Self::Member => "member",
            Self::Viewer => "viewer",
        }
    }

    /// Возвращает `true`, если роль относится к управляющим workspace (`owner` или `admin`).
    pub const fn is_manager(self) -> bool {
        matches!(self, Self::Owner | Self::Admin)
    }

    /// Разбирает строковое значение роли без аллокаций.
    pub fn parse(value: &str) -> Option<Self> {
        match value {
            "owner" => Some(Self::Owner),
            "admin" => Some(Self::Admin),
            "member" => Some(Self::Member),
            "viewer" => Some(Self::Viewer),
            _ => None,
        }
    }
}

impl PartialOrd for Role {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Role {
    fn cmp(&self, other: &Self) -> Ordering {
        self.rank().cmp(&other.rank())
    }
}

impl fmt::Display for Role {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Role {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s).ok_or_else(|| {
            AppError::validation(format!(
                "Недопустимая роль '{s}': ожидается одна из owner, admin, member, viewer"
            ))
        })
    }
}

/// Уровень видимости проекта внутри workspace.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProjectVisibility {
    /// Проект виден всем участникам workspace.
    #[default]
    Workspace,
    /// Закрытый проект: виден только менеджерам workspace (`owner`/`admin`) и явным участникам (`project_members`).
    Restricted,
}

impl ProjectVisibility {
    /// Все допустимые значения видимости проекта.
    pub const ALL: [Self; 2] = [Self::Workspace, Self::Restricted];

    /// Каноническое строковое представление для PostgreSQL и API.
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Workspace => "workspace",
            Self::Restricted => "restricted",
        }
    }

    /// Разбирает строковое значение видимости.
    pub fn parse(value: &str) -> Option<Self> {
        match value {
            "workspace" => Some(Self::Workspace),
            "restricted" => Some(Self::Restricted),
            _ => None,
        }
    }
}

impl fmt::Display for ProjectVisibility {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ProjectVisibility {
    type Err = AppError;

    fn from_str(s: &str) -> Result<Self> {
        Self::parse(s).ok_or_else(|| {
            AppError::validation("visibility должна быть одной из: workspace, restricted")
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn role_ranks_and_ordering() {
        assert_eq!(Role::Owner.rank(), 3);
        assert_eq!(Role::Admin.rank(), 2);
        assert_eq!(Role::Member.rank(), 1);
        assert_eq!(Role::Viewer.rank(), 0);
        assert!(Role::Owner > Role::Admin);
        assert!(Role::Admin > Role::Member);
        assert!(Role::Member > Role::Viewer);
        assert!(Role::Owner.is_manager());
        assert!(Role::Admin.is_manager());
        assert!(!Role::Member.is_manager());
        assert!(!Role::Viewer.is_manager());
    }

    #[test]
    fn role_and_visibility_roundtrip_str() {
        for role in Role::ALL {
            assert_eq!(Role::from_str(role.as_str()).expect("parse role"), role);
            assert_eq!(role.to_string(), role.as_str());
        }
        assert!(Role::from_str("superadmin").is_err());

        for vis in ProjectVisibility::ALL {
            assert_eq!(
                ProjectVisibility::from_str(vis.as_str()).expect("parse visibility"),
                vis
            );
            assert_eq!(vis.to_string(), vis.as_str());
        }
        assert!(ProjectVisibility::from_str("private").is_err());
    }
}
