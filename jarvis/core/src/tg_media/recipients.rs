use std::collections::{BTreeMap, BTreeSet};
#[derive(Debug, PartialEq, Eq)]
pub enum ChoiceError {
    Missing,
    Ambiguous,
    Invalid,
}
#[derive(Default)]
pub struct Recipients {
    pub ids: Vec<String>,
    aliases: BTreeMap<String, BTreeSet<String>>,
}
fn words(s: &str) -> Vec<String> {
    s.to_lowercase()
        .replace('ё', "е")
        .split(|c: char| !c.is_alphabetic())
        .filter(|s| !s.is_empty())
        .map(str::to_owned)
        .collect()
}
fn canonical(s: &str) -> &str {
    match s {
        "маме" | "маму" | "мамой" => "мама",
        "папе" | "папу" | "папой" => "папа",
        "брату" | "брата" | "братом" => "брат",
        _ => s,
    }
}
impl Recipients {
    pub fn parse(raw: &str) -> Self {
        let mut r = Self::default();
        for chunk in raw.split(|c: char| !c.is_ascii_digit() && c != '-') {
            if chunk != "-"
                && !chunk.is_empty()
                && chunk
                    .strip_prefix('-')
                    .unwrap_or(chunk)
                    .chars()
                    .all(|c| c.is_ascii_digit())
                && !r.ids.iter().any(|id| id == chunk)
            {
                r.ids.push(chunk.into());
            }
        }
        for item in raw.split([',', ';', '\n']) {
            let Some((name, id)) = item.split_once('=') else {
                continue;
            };
            let id = id.trim();
            if !r.ids.iter().any(|allowed| allowed == id) {
                continue;
            }
            let names = words(name);
            if names.len() != 1 {
                continue;
            }
            r.aliases
                .entry(canonical(&names[0]).into())
                .or_default()
                .insert(id.into());
        }
        r
    }
    pub fn followup_only(&self, text: &str) -> bool {
        let w = words(text);
        (w.len() == 1 && self.aliases.contains_key(canonical(&w[0])))
            || (w.len() == 2 && w[0] == "для" && self.aliases.contains_key(canonical(&w[1])))
    }
    pub fn names(&self) -> Vec<String> {
        self.aliases.keys().cloned().collect()
    }
    pub fn resolve(&self, text: &str, hint: Option<&str>) -> Result<String, ChoiceError> {
        let mut found = BTreeSet::new();
        let prefix = text.split(':').next().unwrap_or(text);
        let tokens = words(prefix);
        let verbs = [
            "отправь",
            "отправить",
            "напиши",
            "написать",
            "пришли",
            "пошли",
            "скинь",
            "передай",
            "сообщи",
        ];
        let nouns = [
            "сообщение",
            "фото",
            "картинку",
            "изображение",
            "список",
            "файл",
            "текст",
        ];
        for (i, word) in tokens.iter().enumerate() {
            let addressed = tokens.len() == 1
                || i > 0
                    && (verbs.contains(&tokens[i - 1].as_str())
                        || tokens[i - 1] == "для"
                        || (nouns.contains(&tokens[i - 1].as_str()) && word != canonical(word))
                        || (tokens[i - 1] == "и" && !found.is_empty()));
            if addressed {
                if let Some(ids) = self.aliases.get(canonical(word)) {
                    found.extend(ids.iter().cloned());
                }
            }
        }
        if let Some(hint) = hint.filter(|s| !s.trim().is_empty()) {
            let names = words(hint);
            if names.len() != 1 {
                return Err(ChoiceError::Invalid);
            }
            let Some(ids) = self.aliases.get(canonical(&names[0])) else {
                return Err(ChoiceError::Invalid);
            };
            if !found.is_empty() && found.iter().any(|id| !ids.contains(id)) {
                return Err(ChoiceError::Invalid);
            }
        }
        if found.len() > 1 {
            return Err(ChoiceError::Ambiguous);
        }
        if let Some(id) = found.into_iter().next() {
            return Ok(id);
        }
        if self.ids.len() == 1 {
            return Ok(self.ids[0].clone());
        }
        Err(ChoiceError::Missing)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn two_users_never_pick_a_default() {
        let r = Recipients::parse("мама=111, папа=222");
        assert_eq!(r.resolve("отправь список", None), Err(ChoiceError::Missing));
    }
    #[test]
    fn named_parent_and_cases_are_unambiguous() {
        let r = Recipients::parse("мама=111, папа=222");
        assert_eq!(r.resolve("отправь маме список", None), Ok("111".into()));
        assert_eq!(r.resolve("папе", None), Ok("222".into()));
        assert_eq!(
            r.resolve("отправь маме и папе", None),
            Err(ChoiceError::Ambiguous)
        );
    }
    #[test]
    fn model_hint_cannot_invent_the_recipient() {
        let r = Recipients::parse("мама=111, папа=222");
        assert_eq!(
            r.resolve("отправь список", Some("папа")),
            Err(ChoiceError::Missing)
        );
        assert_eq!(
            r.resolve("отправь маме список", Some("222")),
            Err(ChoiceError::Invalid)
        );
        assert_eq!(
            r.resolve("отправь маме список", Some("папа")),
            Err(ChoiceError::Invalid)
        );
    }
    #[test]
    fn single_user_is_preserved_and_ids_are_deduplicated() {
        let r = Recipients::parse("111,111");
        assert_eq!(r.resolve("отправь", None), Ok("111".into()));
    }
    #[test]
    fn aliases_must_be_unique_and_ids_are_not_names() {
        let r = Recipients::parse("мама=111, мама=222");
        assert_eq!(r.resolve("маме", None), Err(ChoiceError::Ambiguous));
        let r = Recipients::parse("111,222");
        assert_eq!(r.resolve("отправь 111", None), Err(ChoiceError::Missing));
    }
    #[test]
    fn third_chat_is_explicit_and_fourth_is_never_allowed() {
        let r = Recipients::parse("мама=111, папа=222, брат=333");
        assert_eq!(r.resolve("отправь брату", None), Ok("333".into()));
        assert_eq!(r.resolve("для брата", None), Ok("333".into()));
        assert_eq!(r.resolve("отправь", None), Err(ChoiceError::Missing));
        assert!(!r.ids.contains(&"444".into()));
    }
    #[test]
    fn names_do_not_match_as_substrings() {
        let r = Recipients::parse("мама=111, папа=222");
        assert_eq!(
            r.resolve("панама и папайя", None),
            Err(ChoiceError::Missing)
        );
    }
    #[test]
    fn message_body_is_not_a_recipient() {
        let r = Recipients::parse("мама=111, папа=222, брат=333");
        assert_eq!(
            r.resolve("Отправь сообщение: мама уже дома", Some("мама")),
            Err(ChoiceError::Missing)
        );
        assert_eq!(
            r.resolve("отправь сообщение мама уже дома", None),
            Err(ChoiceError::Missing)
        );
        assert_eq!(
            r.resolve("Отправь папе сообщение: мама уже дома", None),
            Ok("222".into())
        );
    }
}
